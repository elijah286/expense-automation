"""Verify receipt drops and picker uploads in an isolated browser session."""

import base64
import io
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageChops
from playwright.sync_api import expect, sync_playwright

from expense_lines_cache import (
    load_receipt_line_matches,
    save_analyses_snapshot,
    save_approved_matches,
    save_expense_lines_cache,
    save_receipt_line_matches,
)
from persistence.atomic_json import atomic_write_json
from web.service import ExpenseService


_SERVER = """
import sys
from pathlib import Path
import web.env_paths
root = Path(sys.argv[1])
web.env_paths.user_data_dir = lambda: root
import local_qwen
import web.app as module
from web.service import ExpenseService
module.svc = ExpenseService(root)
module.svc.credentials_ready = lambda: (root / 'setup-complete').exists()
local_qwen.local_qwen_supported = lambda: True
local_qwen.local_qwen_installed = lambda app_dir: True
module._schedule_keychain_consent_if_needed = lambda: None
module._launch_splash = lambda: None
module._ensure_update_check = lambda: None

# Simulate a full disk even when the failing task tries to log its own error.
original_write_text = Path.write_text
def write_text(path, *args, **kwargs):
    if path.parent.name == "automation-logs" and "simulated-full-drive" in path.name:
        import errno
        raise OSError(errno.ENOSPC, "simulated log failure")
    return original_write_text(path, *args, **kwargs)
Path.write_text = write_text

@module.ui.page("/test-local-limits")
def test_local_limits():
    import threading
    from unittest.mock import patch
    import local_receipts
    from local_qwen import LOCAL_WARNING_PREFIX

    def simulate(condition):
        def run(on_status):
            if condition == "disk":
                import errno
                raise OSError(errno.ENOSPC, "simulated full disk")
            if condition == "failed":
                on_status(LOCAL_WARNING_PREFIX + "Could not scan sample.jpg. Check the original.")
                return {"analyzed": 0}
            if condition == "recovered":
                payment = {"vendor": "Paper Store", "receipt_date": "March 19, 2026",
                           "total_amount": 18.50, "currency": "USD"}
                with patch("local_qwen._read_image", side_effect=[local_qwen._ContextLimit(), payment]), \
                     patch("local_receipts.read_receipt_text", return_value="Total USD 18.50"):
                    local_receipts.analyze_receipts_locally(
                        [str(root / "fixture.png")], root, on_status=on_status, cancel_check=lambda: False,
                    )
                return {"analyzed": 1}
            raise MemoryError()
        title = "simulated-full-drive" if condition == "disk" else "Local test"
        module._run_background(title, run, "", cancel_event=threading.Event())

    def refresh():
        entries, _ = module.activity_log.get_entries_since()
        output.set_text(" ".join(e.message for e in entries))

    output = module.ui.label()
    module.ui.timer(0.1, refresh)
    module.ui.button("Test memory failure", on_click=lambda: simulate("memory"))
    module.ui.button("Test disk failure", on_click=lambda: simulate("disk"))
    module.ui.button("Test failed scan", on_click=lambda: simulate("failed"))
    module.ui.button("Test shorter scan", on_click=lambda: simulate("recovered"))

report = module.svc.create_expense_report_group('Travel')
image = (root / 'fixture.png').read_bytes()
paths = [module.svc.import_uploaded_content(f'old-{i:02}.png', image) for i in range(24)]
module.svc.assign_receipts_to_report(paths, report.id)
(root / 'report-id').write_text(report.id, encoding='utf-8')
module.ui.run(host='127.0.0.1', port=int(sys.argv[2]), show=False, reload=False)
"""


class DocumentImportBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.data_dir = Path(temp.name)
        cls.setup_marker = cls.data_dir / "setup-complete"
        cls.setup_marker.touch()
        image = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image, format="PNG")
        cls.image = image.getvalue()
        (cls.data_dir / "fixture.png").write_bytes(cls.image)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.base = f"http://127.0.0.1:{port}"
        log = (cls.data_dir / "server.log").open("w+")
        cls.addClassCleanup(log.close)
        server = subprocess.Popen(
            [sys.executable, "-c", _SERVER, str(cls.data_dir), str(port)],
            cwd=Path(__file__).resolve().parents[1], stdout=log, stderr=log,
        )

        def stop_server():
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=10)

        cls.addClassCleanup(stop_server)
        for _ in range(100):
            if server.poll() is not None:
                break
            try:
                with urllib.request.urlopen(cls.base + "/documents", timeout=1):
                    break
            except urllib.error.HTTPError as error:
                log.seek(0)
                raise RuntimeError(f"Could not load Documents:\n{log.read()}") from error
            except (urllib.error.URLError, TimeoutError):
                time.sleep(0.1)
        else:
            raise RuntimeError("The Documents test server did not start")
        log.seek(0)
        if server.poll() is not None or not (cls.data_dir / "report-id").exists():
            raise RuntimeError(log.read())

        cls.report_id = (cls.data_dir / "report-id").read_text(encoding="utf-8")
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 720}, color_scheme="light")
        self.addCleanup(self.page.close)
        self.page.route("**/*", lambda route: route.continue_()
                        if route.request.url.startswith(self.base + "/") else route.abort())

    def test_first_launch_opens_settings_when_browser_storage_is_denied(self):
        self.setup_marker.unlink()
        self.addCleanup(self.setup_marker.touch)
        self.page.add_init_script("""
            for (const key of ["localStorage", "sessionStorage"]) {
                Object.defineProperty(window, key, {
                    configurable: true,
                    get() { throw new DOMException("Storage blocked", "SecurityError"); }
                });
            }
        """)
        self.page.goto(self.base + "/")
        expect(self.page).to_have_url(self.base + "/settings")
        expect(self.page.get_by_label("Portal URL", exact=True)).to_be_editable()
        expect(self.page.locator(".ea-view-loading")).to_be_hidden()
        self.page.get_by_title("Switch theme").click()
        self.page.locator("#ea-theme-item-dark").click()
        expect(self.page.locator("html")).to_have_class(re.compile(r"\bea-dark\b"))

    def test_settings_recovers_from_an_interrupted_script_download(self):
        self.page.clock.install()
        self.page.route("**/nicegui.js", lambda route: route.abort(), times=1)
        self.page.goto(self.base + "/settings")
        expect(self.page.locator(".ea-view-loading")).to_be_visible()
        self.page.clock.fast_forward(11000)
        expect(self.page.get_by_label("Portal URL", exact=True)).to_be_editable()
        expect(self.page.locator(".ea-view-loading")).to_be_hidden()
        self.assertFalse(self.page.evaluate("!!history.state?.eaRetried"))

    def test_persistent_script_failure_stops_after_one_retry_and_offers_reload(self):
        self.page.clock.install()
        self.page.route("**/nicegui.js", lambda route: route.abort())
        self.page.goto(self.base + "/settings")
        with self.page.expect_event("load"):
            self.page.clock.fast_forward(11000)
        self.assertTrue(self.page.evaluate("!!history.state?.eaRetried"))
        self.page.clock.fast_forward(11000)
        reload_button = self.page.get_by_role("button", name="Reload", exact=True)
        expect(reload_button).to_be_visible()
        self.page.unroute("**/nicegui.js")
        reload_button.click()
        expect(self.page.get_by_label("Portal URL", exact=True)).to_be_editable()
        expect(self.page.locator(".ea-view-loading")).to_be_hidden()

    def test_local_resource_errors_and_unrecoverable_scans_stay_visible(self):
        self.page.goto(self.base + "/test-local-limits")
        for button, cause, action in (
            ("Test memory failure", "enough memory for Qwen", "Close other memory-intensive apps"),
            ("Test disk failure", "disk or storage quota", "Free space"),
            ("Test failed scan", "sample.jpg", "Check the original"),
        ):
            self.page.get_by_role("button", name=button).click()
            dialog = self.page.get_by_role("dialog")
            expect(dialog).to_contain_text(cause)
            expect(dialog).to_contain_text(action)
            expect(dialog).to_contain_text("No receipts were sent to OpenAI")
            self.page.keyboard.press("Escape")
            expect(dialog).to_be_visible()
            dialog.get_by_role("button", name="Close").click()
            expect(dialog).not_to_be_visible()

    def test_local_recovery_is_in_activity_without_a_dialog(self):
        self.page.goto(self.base + "/test-local-limits")
        self.page.get_by_role("button", name="Test shorter scan").click()
        expect(self.page.get_by_text("fixture.png · Page 1. Local retry completed", exact=False)).to_be_visible()
        expect(self.page.get_by_text("skipped the item list", exact=False)).to_be_visible()
        expect(self.page.get_by_text("Local test complete", exact=False)).to_be_visible()
        expect(self.page.get_by_role("dialog")).to_have_count(0)

    def _drop_files(self, *names, selector=".page-container", content=None):
        transfer = self.page.evaluate_handle(
            """([names, image]) => {
                const transfer = new DataTransfer();
                const bytes = Uint8Array.from(atob(image), char => char.charCodeAt(0));
                for (const name of names) transfer.items.add(new File([bytes], name));
                return transfer;
            }""",
            [names, base64.b64encode(self.image if content is None else content).decode("ascii")],
        )
        try:
            for event in ("dragenter", "dragover", "drop"):
                self.page.locator(selector).first.dispatch_event(event, {"dataTransfer": transfer})
        finally:
            transfer.dispose()

    def _expect_highlighted(self, *names):
        highlighted = self.page.locator(".receipt-import-highlight .receipt-card")
        expect(highlighted).to_have_count(len(names))
        for name in names:
            row = highlighted.filter(has=self.page.get_by_text(name, exact=True))
            expect(row).to_have_css("background-color", "rgb(239, 246, 255)")
            expect(row).to_be_in_viewport(ratio=0.9)

    def test_drop_from_transactions_keeps_report_context_without_assigning_receipts(self):
        service = ExpenseService(self.data_dir)
        assignments = service.get_receipt_report_assignments()
        self.page.goto(f"{self.base}/transactions?report={self.report_id}")
        self._drop_files("dropped-a.png", "dropped-b.png", "not-a-receipt.txt")

        expect(self.page).to_have_url(f"{self.base}/documents?report={self.report_id}")
        self._expect_highlighted("dropped-a.png", "dropped-b.png")
        expect(self.page.get_by_text("1 file was not added.", exact=False)).to_be_visible()
        self.page.reload()
        expect(self.page.get_by_text("dropped-a.png", exact=True)).to_be_visible()
        expect(self.page.get_by_text("dropped-b.png", exact=True)).to_be_visible()
        expect(self.page.locator(".receipt-import-highlight")).to_have_count(0)
        self.assertEqual(service.get_receipt_report_assignments(), assignments)

    def test_picker_reveals_the_new_copy_not_an_existing_document_with_the_same_name(self):
        self.page.goto(f"{self.base}/documents?report={self.report_id}")
        expect(self.page.get_by_text("old-23.png", exact=True)).not_to_be_in_viewport()
        with self.page.expect_file_chooser(timeout=5000) as picker:
            self.page.get_by_role("button", name="Add Files", exact=True).click()
        picker.value.set_files({"name": "old-00.png", "mimeType": "image/png", "buffer": self.image})

        self._expect_highlighted("old-00_1.png")
        expect(self.page.get_by_text("old-00.png", exact=True)).not_to_be_in_viewport()

    def test_drop_from_history_reveals_documents_without_oracle_setup(self):
        self.setup_marker.unlink()
        self.addCleanup(self.setup_marker.touch)
        self.page.goto(self.base + "/history")
        self._drop_files("not-a-receipt.txt")
        expect(self.page.get_by_text("Choose images, PDFs, HTML receipts or exported email (.eml).", exact=True)).to_be_visible()
        expect(self.page).to_have_url(self.base + "/history")

        self._drop_files("without-setup.png")
        expect(self.page).to_have_url(self.base + "/documents")
        self._expect_highlighted("without-setup.png")

        self.page.goto(self.base + "/documents?report=__uncategorized__")
        self._drop_files("uncategorized.png")
        expect(self.page).to_have_url(self.base + "/documents?report=__uncategorized__")
        self._expect_highlighted("uncategorized.png")

    def test_html_can_be_picked_or_dropped_and_previewed_without_loading_the_page(self):
        html = b"""<h1>Sample Air</h1><table><tr><td>Paid by card</td><td>USD 42.00</td></tr></table>
            <script>window.htmlReceiptScriptRan = true;</script>
            <style>@import url('/unused-receipt-style.css');</style>
            <img src="/unused-receipt-logo.png"><iframe src="/unused-receipt-frame"></iframe>"""
        receipt_requests = []
        self.page.on("request", lambda request: receipt_requests.append(request.url)
                     if "/unused-receipt-" in request.url else None)
        self.page.goto(f"{self.base}/documents?report={self.report_id}")
        with self.page.expect_file_chooser() as picker:
            self.page.get_by_role("button", name="Add Files", exact=True).click()
        accept = picker.value.element.get_attribute("accept").split(",")
        self.assertTrue({".html", ".htm"}.issubset(accept))
        picker.value.set_files({"name": "seat-picker.HTML", "mimeType": "text/html", "buffer": html})
        self._expect_highlighted("seat-picker.HTML")

        self._drop_files("seat-drop.htm", content=html)
        self._expect_highlighted("seat-drop.htm")
        row = self.page.locator(".receipt-import-highlight .receipt-card")
        expect(row.locator(".receipt-thumbnail.preview-ready img")).to_be_visible()
        row.get_by_text("seat-drop.htm", exact=True).click()
        self.page.get_by_role("button", name="Open full receipt viewer", exact=True).click()
        dialog = self.page.get_by_role("dialog")
        expect(dialog.get_by_text("Paid by card USD 42.00", exact=False)).to_be_visible()
        expect(dialog.get_by_text("htmlReceiptScriptRan", exact=False)).to_have_count(0)
        self.assertFalse(self.page.evaluate("() => window.htmlReceiptScriptRan === true"))
        self.assertEqual(receipt_requests, [])
        original = self.data_dir / "receipt-imports" / "seat-drop.htm"
        self.assertEqual(original.read_bytes(), html)
        self.assertEqual(self.page.request.get(self.base + "/api/image", params={"path": str(original)}).status, 404)

    @contextmanager
    def _hold_view_startup(self, href, *, from_sidebar=False):
        script = "**/nicegui.js"
        pending = []
        hold_script = pending.append
        self.page.route(script, hold_script)
        try:
            with self.page.expect_request(script):
                if from_sidebar:
                    self.page.locator(f'.q-drawer a[href="{href}"]').click(no_wait_after=True)
                    self.page.wait_for_url(self.base + href, wait_until="commit")
                else:
                    self.page.goto(self.base + href, wait_until="commit")
            expect(self.page.locator(".ea-header")).to_have_count(0)
            yield
        finally:
            self.page.unroute(script, hold_script)
            for route in pending:
                route.continue_()

    def _expect_navigation_theme(self, href, scheme):
        body = self.page.locator("body")
        theme_class = re.compile(rf"\bbody--{scheme}\b")
        expect(body).to_have_class(theme_class)
        background = body.evaluate("el => getComputedStyle(el).backgroundColor")
        with self._hold_view_startup(href, from_sidebar=True):
            expect(body).to_have_css("background-color", background)
            root = self.page.locator("html")
            expect(root).to_have_css("background-color", background)
            expect(root).to_have_css("color-scheme", scheme)
        expect(body).to_have_class(theme_class)
        expect(body).to_have_css("background-color", background)

    def test_saved_dark_theme_paints_before_the_next_view_mounts(self):
        self.page.goto(f"{self.base}/documents?report={self.report_id}")
        self.page.get_by_title("Switch theme").click()
        self.page.get_by_text("Dark", exact=True).click()
        self._expect_navigation_theme(f"/transactions?report={self.report_id}", "dark")

    def test_navigation_follows_system_theme_unless_light_is_selected(self):
        self.page.goto(self.base + "/history")
        self.page.emulate_media(color_scheme="dark")
        self._expect_navigation_theme("/documents", "dark")
        self.page.get_by_title("Switch theme").click()
        self.page.get_by_text("Light", exact=True).click()
        self._expect_navigation_theme("/history", "light")

    def test_sidebar_switch_keeps_history_visible_until_documents_mounts(self):
        self.page.emulate_media(color_scheme="dark", reduced_motion="reduce")
        self.page.goto(self.base + "/history")
        title = self.page.locator(".page-container .section-title")
        expect(title).to_have_text("History")
        box = title.bounding_box()
        self.assertIsNotNone(box)
        cdp = self.page.context.new_cdp_session(self.page)
        self.addCleanup(cdp.detach)

        def capture_title_region():
            image = cdp.send("Page.captureScreenshot", {"clip": {**box, "scale": 1}})
            return Image.open(io.BytesIO(base64.b64decode(image["data"]))).convert("RGB")

        before = capture_title_region()
        with self._hold_view_startup("/documents", from_sidebar=True):
            self.page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            during = capture_title_region()
            self.assertIsNone(ImageChops.difference(before, during).getbbox(),
                              "History disappeared before Documents was ready")

        expect(self.page.get_by_role("button", name="Add Files", exact=True)).to_be_visible()
        self.page.go_back()
        expect(title).to_have_text("History")

    def test_direct_open_shows_a_loading_status_until_the_view_mounts(self):
        status = self.page.get_by_role("status").filter(has_text="Opening Documents")
        with self._hold_view_startup("/documents"):
            expect(status).to_be_visible()

        expect(self.page.get_by_role("button", name="Add Files", exact=True)).to_be_visible()
        expect(status).to_be_hidden()

    def test_dashboard_preserves_settings_handoff_then_links_to_oracle_import(self):
        self.setup_marker.unlink()
        self.addCleanup(self.setup_marker.touch)
        self.page.goto(self.base + "/")
        expect(self.page).to_have_url(self.base + "/settings")

        self.setup_marker.touch()
        self.page.goto(self.base + "/")
        self.page.get_by_role("button", name="Import from Oracle").click()
        expect(self.page).to_have_url(self.base + "/transactions")
        expect(self.page.get_by_role("button", name="Scrape Transactions")).to_be_visible()

    def test_dashboard_promotes_receipt_upload_only_after_matching_checks_the_files(self):
        save_expense_lines_cache(self.data_dir, [
            {"line_id": "one", "merchant_name": "Sample Hotel", "amount": "42.00", "currency": "USD"},
        ])
        self.addCleanup(save_expense_lines_cache, self.data_dir, [])
        self.addCleanup(save_analyses_snapshot, self.data_dir, [])
        self.page.set_viewport_size({"width": 375, "height": 680})
        self.page.emulate_media(color_scheme="dark")
        self.page.goto(self.base + "/")
        expect(self.page.locator("body")).to_have_class(re.compile(r"\bbody--dark\b"))
        nav = self.page.locator(".hamburger-btn")
        transactions = self.page.get_by_role("link", name=re.compile("Transactions$")).first
        nav.click()
        transactions.click()
        expect(self.page).to_have_url(self.base + "/transactions")
        self.page.goto(self.base + "/")
        expect(self.page.get_by_role("heading", name="Find matches first")).to_be_visible()
        expect(self.page.get_by_text("1 not yet assessed", exact=True)).to_be_visible()

        available = ExpenseService(self.data_dir).get_receipts()
        save_analyses_snapshot(self.data_dir, [{"source_file": receipt.source_file} for receipt in available])
        self.page.get_by_role("button", name="Run Auto-Match (1)", exact=True).click()
        picker = self.page.get_by_role("dialog", name="Choose a receipt AI provider")
        expect(picker.get_by_text("Auto-Match will check 1 unmatched transaction for receipt matches.")).to_be_visible()
        picker.get_by_role("button", name="Local Qwen", exact=True).click()
        picker.get_by_role("button", name="Continue with Qwen").click()
        expect(self.page.get_by_role("heading", name="1 transaction needs a receipt")).to_be_visible(timeout=10000)

        dashboard = self.page.locator(".dashboard")
        hero = self.page.get_by_role("region", name="Next up")
        snapshot = self.page.get_by_role("region", name="Workspace snapshot")
        self.assertTrue(dashboard.evaluate("el => el.scrollWidth <= el.clientWidth"))
        self.assertLess(hero.bounding_box()["y"], snapshot.bounding_box()["y"])
        choose = hero.get_by_role("button", name="Choose files")
        expect(choose).to_be_in_viewport()
        self.page.set_viewport_size({"width": 1280, "height": 720})
        self.page.emulate_media(color_scheme="light")
        with self.page.expect_file_chooser() as picker:
            choose.focus()
            choose.press("Enter")
        picker.value.set_files({"name": "dashboard-picker.png", "mimeType": "image/png", "buffer": self.image})
        expect(self.page).to_have_url(self.base + "/documents")
        self._expect_highlighted("dashboard-picker.png")

        self.page.goto(self.base + "/")
        expect(self.page.get_by_role("heading", name="Find matches first")).to_be_visible()
        self._drop_files("dashboard-drop.png", selector=".dashboard-drop")
        expect(self.page).to_have_url(self.base + "/documents")
        self._expect_highlighted("dashboard-drop.png")

    def test_auto_match_discloses_and_checks_only_six_of_54_report_transactions(self):
        service = ExpenseService(self.data_dir)
        unmatched = [f"check-{i}" for i in range(6)]
        linked = [f"linked-{i}" for i in range(47)]
        in_report = [*unmatched, *linked, "marked"]
        save_expense_lines_cache(self.data_dir, [
            {"line_id": lid, "merchant_name": lid, "amount": "20.00", "currency": "USD"}
            for lid in [*in_report, "outside-report"]
        ])
        self.addCleanup(save_expense_lines_cache, self.data_dir, [])
        service.assign_transactions_to_report(in_report, self.report_id)
        self.addCleanup(service.assign_transactions_to_report, in_report, None)
        save_receipt_line_matches(self.data_dir, {
            lid: {"best_receipt": str(self.data_dir / "fixture.png"), "confidence": 0.70} for lid in linked
        })
        self.addCleanup(save_receipt_line_matches, self.data_dir, {})
        service.mark_receipt_missing("marked")
        save_analyses_snapshot(self.data_dir, [{"source_file": receipt.source_file} for receipt in service.get_receipts()])
        self.addCleanup(save_analyses_snapshot, self.data_dir, [])

        self.page.goto(f"{self.base}/matching?report={self.report_id}")
        expect(self.page.get_by_text("54 transactions", exact=True)).to_be_visible()
        search = self.page.get_by_placeholder("Search matches…")
        search.fill("check-0")
        expect(self.page.get_by_role("button", name="Run Auto-Match (1)", exact=True)).to_be_enabled()
        search.clear()
        self.page.get_by_role("button", name="Run Auto-Match (6)", exact=True).click()
        picker = self.page.get_by_role("dialog", name="Choose a receipt AI provider")
        count = picker.get_by_text("Auto-Match will check 6 unmatched transactions for receipt matches.", exact=True)
        expect(count).to_be_visible()
        picker.get_by_role("button", name="Local Qwen", exact=True).click()
        expect(count).to_be_visible()
        picker.get_by_role("button", name="Continue with Qwen", exact=True).click()
        expect(self.page.locator("#terminal-content")).to_contain_text("Matching complete")
        saved = load_receipt_line_matches(self.data_dir)
        self.assertCountEqual([lid for lid, match in saved.items() if match.get("receipt_assessment")], unmatched)

        for line_id in unmatched:
            service.mark_receipt_missing(line_id)
        expect(self.page.get_by_role("button", name="Run Auto-Match (0)", exact=True)).to_be_disabled()
        self.page.goto(self.base + "/matching?report=__uncategorized__")
        expect(self.page.get_by_role("button", name="Run Auto-Match (1)", exact=True)).to_be_enabled()

    def test_dashboard_shows_ready_action_and_local_time_estimate(self):
        service = ExpenseService(self.data_dir)
        receipt = str(self.data_dir / "fixture.png")
        save_expense_lines_cache(self.data_dir, [{"line_id": "ready", "merchant_name": "Sample Hotel"}])
        self.addCleanup(save_expense_lines_cache, self.data_dir, [])
        save_receipt_line_matches(self.data_dir, {
            "ready": {"best_receipt": receipt, "confidence": 0.95, "suggested_expense_type": "Hotel"},
        })
        self.addCleanup(save_receipt_line_matches, self.data_dir, {})
        save_approved_matches(self.data_dir, {"ready": {"source_file": receipt}})
        self.addCleanup(save_approved_matches, self.data_dir, {})
        atomic_write_json(service._settings_path(), {"portal_expense_types": ["Hotel"]})
        self.addCleanup(service._settings_path().unlink, missing_ok=True)
        service.assign_transactions_to_report(["ready"], self.report_id)
        self.addCleanup(service.assign_transactions_to_report, ["ready"], None)

        now = datetime.now(timezone.utc)
        for report_id, submitted_at, line_count in (
            ("earlier", now, 24),
            ("another", now, 2),
            ("older", datetime(2025, 1, 15, 12, tzinfo=timezone.utc), 1),
        ):
            history_id = service.history.create({
                "report_name": "Earlier report",
                "report_id": report_id,
                "submitted_at": submitted_at.isoformat(),
                "receipts": [],
                "expenses": [
                    {"kind": "credit_card", "id": f"{report_id}-{i}", "match": {
                        "auto_matched": True, "autofilled_for_report": report_id,
                    }} for i in range(line_count)
                ],
            })
            self.addCleanup((service.history.root / history_id / "report.json").unlink)

        self.page.goto(self.base + "/")
        expect(self.page.get_by_role("heading", name="Ready for Oracle")).to_be_visible()
        expect(self.page.get_by_text("1 of 1 ready", exact=True)).to_be_visible()
        impact = self.page.get_by_role("region", name="Personal impact")
        expect(impact.get_by_text("2 h 50 min", exact=True)).to_be_visible()
        expect(impact.get_by_text("3 h 15 min all time", exact=True)).to_be_visible()
        expect(impact.get_by_text("On this device", exact=True)).to_be_visible()
        impact.get_by_text("How this is estimated", exact=True).click()
        expect(impact.get_by_text(
            "26 assisted card transactions this month at 5 minutes each, plus 2 submitted reports "
            "at 20 minutes of overhead each.",
            exact=False,
        )).to_be_visible()
        self.page.get_by_role("button", name="Open Submit").click()
        expect(self.page).to_have_url(self.base + "/submit")


if __name__ == "__main__":
    unittest.main()
