"""Exercise selection and responsiveness on a large Documents list."""

from contextlib import contextmanager
from io import BytesIO
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image
from playwright.sync_api import expect, sync_playwright


_RECEIPT_COUNT = 299
_PREVIEW_URL = re.compile(r"/api/(image|pdf-thumb)\?")
_SERVER = """
import sys
from pathlib import Path
from threading import Event, Semaphore
import pymupdf
from PIL import Image
import web.env_paths
root = Path(sys.argv[1])
web.env_paths.user_data_dir = lambda: root
import web.app as module
import browser_automation
from expense_lines_cache import save_analyses_snapshot
from web.service import ExpenseService
module.svc = ExpenseService(root)
module.svc.credentials_ready = lambda: True
module._schedule_keychain_consent_if_needed = lambda: None
module._launch_splash = lambda: None
steps = Semaphore(0)
snapshot_paused = Event()
snapshot_reading = Event()

def get_receipts():
    if snapshot_paused.is_set():
        snapshot_reading.set()
        if not snapshot_released.wait(timeout=12):
            raise TimeoutError("Test did not release the Documents snapshot")
    return read_receipts()

snapshot_released = Event()
read_receipts = module.svc.get_receipts
module.svc.get_receipts = get_receipts

def scan(paths, *, on_status, cancel_check, on_each):
    results = []
    for path in paths:
        if not steps.acquire(timeout=30):
            raise TimeoutError("Test did not advance scan")
        if cancel_check():
            break
        receipt = Path(path)
        parsed = {"source_file": path, "vendor": f"Scanned {receipt.stem}", "total_amount": 18.50, "currency": "USD"}
        if receipt.suffix == ".png":
            parsed["receipt_date"] = "2026-03-19"
        on_each(parsed)
        results.append(parsed)
    return results

@module.app.post("/test/advance-scan")
async def advance_scan(pause_snapshot: bool = False):
    if pause_snapshot:
        snapshot_paused.set()
    steps.release()
    return {"ok": True}

@module.app.get("/test/snapshot-reading")
async def is_snapshot_reading():
    return {"reading": snapshot_reading.is_set()}

@module.app.post("/test/release-snapshot")
async def release_snapshot():
    snapshot_paused.clear()
    snapshot_released.set()
    return {"ok": True}

image = Image.new("RGB", (20, 30), "white")
analyses = []
for i in range(int(sys.argv[3])):
    if i == 0:
        path = root / "receipt-000.png"
        Image.new("RGB", (2400, 3600), "white").save(path)
    elif i == 1:
        path = root / "receipt-001.pdf"
        with pymupdf.open() as pdf:
            pdf.new_page(width=1200, height=1800).insert_text((72, 72), "Synthetic receipt")
            pdf.save(path)
    else:
        path = root / f"receipt-{i:03d}.png"
        image.save(path)
    vendor = "Cafe" if i < 3 else "Hotel"
    analyses.append({"source_file": str(path), "vendor": f"{vendor} {i:03d}",
                     "total_amount": "12.50", "currency": "USD", "confidence": 0.99})
save_analyses_snapshot(root, analyses)
if sys.argv[4] != "select":
    if sys.argv[4] == "local":
        import local_receipts
        module.svc.save_settings(receipt_mode="local")
        local_receipts.analyze_receipts_locally = lambda paths, app_dir, **kwargs: scan(paths, **kwargs)
    else:
        browser_automation.analyze_receipts_with_llm = lambda paths, model, key, **kwargs: scan(paths, **kwargs)
    report = module.svc.create_expense_report_group("Synthetic travel")
    module.svc.assign_receipts_to_report([a["source_file"] for a in analyses], report.id)
    (root / "report-id").write_text(report.id)
else:
    module._run_background = lambda *args, **kwargs: object()
module.ui.run(host="127.0.0.1", port=int(sys.argv[2]), show=False, reload=False)
"""


class DocumentsSelectionBrowserTests(unittest.TestCase):
    browser_name = "chromium"

    @contextmanager
    def _documents_page(self, *, count=_RECEIPT_COUNT, scan_mode=None, pending_previews=None):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            with open(Path(temp) / "server.log", "w+") as log:
                server = subprocess.Popen(
                    [sys.executable, "-c", _SERVER, temp, str(port), str(count), scan_mode or "select"],
                    cwd=root, stdout=log, stderr=log,
                    env={**os.environ, "PYTHONPATH": str(root), "OPENAI_API_KEY": "synthetic-api-key"},
                )
                try:
                    base = f"http://127.0.0.1:{port}"
                    for _ in range(100):
                        if server.poll() is not None:
                            log.seek(0)
                            self.fail(log.read())
                        try:
                            with urllib.request.urlopen(base + "/settings", timeout=1) as response:
                                self.assertEqual(response.status, 200)
                            break
                        except (urllib.error.URLError, TimeoutError):
                            time.sleep(0.1)
                    else:
                        log.seek(0)
                        self.fail(f"Isolated Documents server did not start:\n{log.read()}")
                    with sync_playwright() as pw:
                        browser = getattr(pw, self.browser_name).launch(headless=True)
                        page = browser.new_page(base_url=base, viewport={"width": 1440, "height": 1000})
                        page.route(lambda url: not url.startswith(base + "/"), lambda route: route.abort())
                        if pending_previews is not None:
                            page.route(_PREVIEW_URL, lambda route: pending_previews.append(route))
                        errors = []
                        page.on("pageerror", lambda exc: errors.append(str(exc)))
                        report = (Path(temp) / "report-id").read_text() if scan_mode else ""
                        page.goto(base + "/documents" + (f"?report={report}" if report else ""),
                                  wait_until="domcontentloaded")
                        page.wait_for_function("window.did_handshake === true")
                        try:
                            yield page
                        finally:
                            if pending_previews is not None:
                                page.unroute(_PREVIEW_URL)
                                for route in pending_previews:
                                    route.abort()
                            page.unroute_all(behavior="wait")
                            browser.close()
                        self.assertEqual(errors, [])
                finally:
                    server.terminate()
                    server.wait(timeout=10)

    def test_fast_scroll_paints_receipt_text_before_previews_finish(self):
        pending = []
        with self._documents_page(pending_previews=pending) as page:
            rows = page.locator(".receipt-card")
            expect(rows).to_have_count(_RECEIPT_COUNT)
            images = rows.locator("img")
            requested = rows.locator("img[src]")
            expect(requested.first).to_be_attached()
            self.assertLess(requested.count(), _RECEIPT_COUNT // 3)
            for index in (150, 298, 55, 0):
                self.assertTrue(rows.nth(index).evaluate("""async row => {
                    row.scrollIntoView({block: "center"});
                    await new Promise(requestAnimationFrame);
                    const {top, left, height} = row.getBoundingClientRect();
                    return row.contains(document.elementFromPoint(left + 140, top + height / 2));
                }"""), f"Receipt {index} was not visible on the next animation frame")
                expect(rows.nth(index)).to_contain_text(f"receipt-{index:03d}.")
            self.assertGreater(len(pending), 0)

            for image in (images.nth(0), images.nth(1)):
                url = image.get_attribute("data-receipt-preview")
                expect(image).to_have_attribute("src", url)
                self.assertFalse(image.evaluate("image => image.complete"))
                preview = page.request.get(url)
                self.assertTrue(preview.ok)
                with Image.open(BytesIO(preview.body())) as thumb:
                    self.assertLessEqual(max(thumb.size), 256)
                full_size = page.request.get(url.split("&thumbnail=", 1)[0])
                self.assertTrue(full_size.ok)
                with Image.open(BytesIO(full_size.body())) as original:
                    self.assertGreater(max(original.size), 256)

    def test_slow_scan_refresh_keeps_scrolling_selection_and_focus_responsive(self):
        with self._documents_page(scan_mode="openai") as page:
            rows = page.locator(".receipt-card")
            drawer = page.locator(".detail-side-drawer")
            page.get_by_text("Cafe 000", exact=True).click()
            drawer.get_by_role("button", name="Rescan", exact=True).click()
            page.get_by_role("button", name="Continue with OpenAI", exact=True).click()
            expect(page.get_by_role("region", name="Background activity")).to_contain_text("Receipt Rescan")
            self.assertTrue(page.request.post("/test/advance-scan?pause_snapshot=true").ok)
            page.wait_for_function(
                "async () => (await (await fetch('/test/snapshot-reading')).json()).reading",
                timeout=6000,
            )

            search = page.get_by_placeholder("Search receipts…")
            search.fill("Hotel")
            expect(rows).to_have_count(_RECEIPT_COUNT - 3, timeout=2000)
            search.clear()
            expect(rows).to_have_count(_RECEIPT_COUNT, timeout=2000)

            target = page.get_by_text("Hotel 210", exact=True)
            target.click(timeout=2000)
            vendor = drawer.get_by_label("Vendor", exact=True)
            expect(vendor).to_have_value("Hotel 210", timeout=2000)
            vendor.focus()
            anchor_row = rows.filter(has=target)
            anchor_id = anchor_row.get_attribute("id")
            scroll = page.evaluate("scrollY")
            self.assertGreater(scroll, 1000)

            self.assertTrue(page.request.post("/test/release-snapshot").ok)
            expect(rows.first).to_contain_text("Scanned receipt-000")
            expect(anchor_row).to_have_attribute("id", anchor_id)
            expect(vendor).to_be_focused()
            self.assertAlmostEqual(page.evaluate("scrollY"), scroll, delta=2)

    def test_select_all_and_deselect_keep_receipt_rows_mounted(self):
        with self._documents_page() as page:
            rows = page.locator(".receipt-card")
            checked_rows = rows.locator('[role="checkbox"][aria-checked="true"]')
            select_all = page.get_by_role("checkbox", name="Select all receipts", exact=True)
            drawer = page.locator(".detail-side-drawer")
            expect(rows).to_have_count(_RECEIPT_COUNT)
            row_ids = rows.evaluate_all("(rows) => rows.map(row => row.id)")

            select_all.click()
            expect(checked_rows).to_have_count(_RECEIPT_COUNT)
            expect(drawer.get_by_text(f"{_RECEIPT_COUNT} documents selected", exact=True)).to_be_visible()
            self.assertTrue(
                rows.evaluate_all("(rows) => rows.map(row => row.id)") == row_ids,
                "Selecting all re-created the receipt rows",
            )
            page.get_by_role("button", name="Delete", exact=True).click()
            expect(page.get_by_role("dialog")).to_contain_text(f"Remove {_RECEIPT_COUNT} receipts")
            page.get_by_role("button", name="Cancel", exact=True).click()

            select_all.click()
            expect(checked_rows).to_have_count(0)
            expect(page.get_by_text(f"{_RECEIPT_COUNT} selected", exact=True)).to_be_hidden()
            self.assertTrue(
                rows.evaluate_all("(rows) => rows.map(row => row.id)") == row_ids,
                "Deselecting all re-created the receipt rows",
            )

            sort = page.locator(".sortable-header").first
            sort.click()
            expect(sort).to_have_text("Vendor / File \u25b2")
            sort.click()
            expect(rows.first).to_contain_text(f"Hotel {_RECEIPT_COUNT - 1:03d}")
            self.assertEqual(rows.evaluate_all("(rows) => rows.map(row => row.id)"), row_ids[::-1])

    def test_filtered_selection_stays_in_sync_with_bulk_actions(self):
        with self._documents_page() as page:
            rows = page.locator(".receipt-card")
            checked_rows = rows.locator('[role="checkbox"][aria-checked="true"]')
            select_all = page.get_by_role("checkbox", name="Select all receipts", exact=True)
            page.get_by_placeholder("Search receipts…").fill("Cafe")
            expect(rows).to_have_count(3)

            rows.first.get_by_role("checkbox").click()
            expect(select_all).to_have_attribute("aria-checked", "mixed")
            drawer = page.locator(".detail-side-drawer")
            expect(drawer.get_by_label("Vendor", exact=True)).to_have_value("Cafe 000")

            select_all.click()
            expect(checked_rows).to_have_count(3)
            expect(page.get_by_text("3 selected", exact=True)).to_be_visible()
            drawer.get_by_role("button", name="Clear selection", exact=True).click()
            expect(checked_rows).to_have_count(0)
            expect(select_all).to_have_attribute("aria-checked", "false")

            select_all.click()
            drawer.get_by_role("button", name="Rescan selected", exact=True).click()
            consent = page.get_by_role("dialog", name="Receipt AI data sharing")
            expect(consent).to_contain_text("rescan 3 receipts")
            consent.get_by_role("button", name="Continue with OpenAI", exact=True).click()
            expect(checked_rows).to_have_count(0)
            expect(select_all).to_have_attribute("aria-checked", "false")

    def test_clear_scan_data_requires_confirmation_and_resets_receipts_outside_search(self):
        with self._documents_page(count=4) as page:
            rows = page.locator(".receipt-card")
            search = page.get_by_placeholder("Search receipts…")
            search.fill("receipt-000")
            expect(rows).to_have_count(1)

            clear = page.get_by_role("button", name="Clear Scan Data", exact=True)
            warning = page.get_by_role("dialog", name="Clear receipt scan data")
            clear.click()
            expect(warning).to_contain_text("including those hidden by search or report filters")
            expect(warning).to_contain_text("This cannot be undone.")
            expect(warning).to_contain_text("Receipt files, transaction matches, and report assignments will be kept.")
            warning.get_by_role("button", name="Cancel", exact=True).click()
            expect(warning).to_be_hidden()
            expect(rows.first).to_contain_text("Cafe 000")

            clear.click()
            warning.get_by_role("button", name="Clear All Scan Data", exact=True).click()
            expect(rows.first).to_contain_text("Not yet reviewed")
            expect(search).to_have_value("receipt-000")
            expect(clear).to_be_hidden()
            expect(page.get_by_role("button", name="Scan Unreviewed (4)", exact=True)).to_be_visible()
            page.reload()
            expect(rows.get_by_text("Not yet reviewed", exact=True)).to_have_count(4)

    def test_bulk_rescan_banner_reports_progress_and_returns_to_the_scoped_page(self):
        with self._documents_page(count=2, scan_mode="openai") as page:
            documents_url = page.url
            search = page.get_by_placeholder("Search receipts…")
            search.fill("Cafe")
            page.get_by_role("checkbox", name="Select all receipts").click()
            page.get_by_role("button", name="Rescan selected", exact=True).click()
            page.get_by_role("button", name="Continue with OpenAI", exact=True).click()

            banner = page.get_by_role("region", name="Background activity")
            status = banner.get_by_role("status")
            progress = banner.get_by_role("progressbar")
            open_terminal = banner.get_by_role("button", name="Open Terminal", exact=True)
            badge = page.locator("#terminal-badge-text")
            terminal = page.locator("#terminal-content")
            at_start = "Receipt Rescan (0%, 0/2 scanned)"
            half_done = "Receipt Rescan (50%, 1/2 scanned)"
            expect(badge).to_have_text(at_start)
            expect(status).to_contain_text("Receipt Rescan")
            expect(progress).to_have_attribute("value", "0")
            expect(terminal).to_be_hidden()
            open_terminal.press("Enter")
            expect(terminal).to_be_visible()
            expect(page).to_have_url(documents_url)
            expect(search).to_have_value("Cafe")

            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(status).to_contain_text("50% · 1/2 scanned")
            expect(progress).to_have_attribute("value", "50")
            expect(badge).to_have_text(half_done)

            page.goto(urllib.parse.urljoin(documents_url, "/history"))
            expect(terminal).to_be_hidden()
            expect(status).to_contain_text("50% · 1/2 scanned")
            open_terminal.click()
            expect(page).to_have_url(documents_url)
            expect(terminal).to_be_visible()
            expect(terminal).to_contain_text("Total: 18.50 USD")

            page.locator("#terminal-header .terminal-title").click()
            cancel = banner.get_by_role("button", name="Cancel", exact=True)
            cancel.click()
            expect(status).to_contain_text("Stopping operation...")
            expect(cancel).to_be_disabled()
            expect(terminal).to_be_hidden()
            expect(page).to_have_url(documents_url)
            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(banner).to_be_hidden()
            page.locator("#terminal-header .terminal-title").click()
            expect(terminal).to_contain_text("Receipt scan results: 1/2 scanned;")
            expect(terminal).to_contain_text("Receipt Rescan stopped by user")

    def test_rescan_banner_reopens_the_specific_receipt_and_keeps_showing_status(self):
        with self._documents_page(count=2, scan_mode="openai") as page:
            documents_url = page.url
            page.get_by_text("Cafe 001", exact=True).click()
            drawer = page.locator(".detail-side-drawer")
            drawer.get_by_role("button", name="Rescan", exact=True).click()
            page.get_by_role("button", name="Continue with OpenAI", exact=True).click()

            banner = page.get_by_role("region", name="Background activity")
            expect(banner).to_be_visible()
            page.goto(urllib.parse.urljoin(documents_url, "/history"))
            terminal = page.locator("#terminal-content")
            banner.get_by_role("button", name="Open Terminal", exact=True).click()
            expect(terminal).to_be_visible()
            self.assertTrue(page.url.startswith(documents_url + "&receipt="))
            expect(drawer.get_by_label("Vendor", exact=True)).to_have_value("Cafe 001")

            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(banner).to_be_hidden()
            expect(terminal).to_contain_text("Receipt Rescan complete")
            expect(drawer.get_by_label("Vendor", exact=True)).to_have_value("Scanned receipt-001")

    def test_local_rescan_banner_tracks_progress_without_blocking_the_app(self):
        with self._documents_page(count=2, scan_mode="local") as page:
            page.set_viewport_size({"width": 1050, "height": 770})
            documents_url = page.url
            banner = page.get_by_role("region", name="Background activity")
            progress = banner.get_by_role("progressbar")
            terminal = page.locator("#terminal-content")
            expect(banner).to_be_hidden()

            page.get_by_role("checkbox", name="Select all receipts").click()
            page.get_by_role("button", name="Rescan selected", exact=True).click()
            warning = page.get_by_role("dialog", name="Local model: performance and battery")
            expect(warning).to_contain_text("rescan 2 receipts")
            warning.get_by_role("button", name="Continue with Qwen").click()
            expect(warning).to_have_count(0, timeout=3000)
            expect(banner).to_contain_text("Local Qwen")
            expect(banner).to_be_in_viewport(ratio=1)
            expect(banner.get_by_role("status")).to_contain_text("0% · 0/2 scanned")
            expect(progress).to_have_attribute("value", "0")

            page.get_by_placeholder("Search receipts…").fill("Cafe 001")
            expect(page.locator(".receipt-card")).to_have_count(1)
            page.locator("#terminal-header .terminal-title").click()
            expect(terminal).to_be_visible()
            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(progress).to_have_attribute("value", "50")

            page.get_by_role("link", name="History").click()
            expect(page).to_have_url(re.compile(r"/history$"))
            expect(banner.get_by_role("status")).to_contain_text("50% · 1/2 scanned")
            expect(progress).to_have_attribute("value", "50")
            expect(terminal).to_be_hidden()
            banner.get_by_role("button", name="Open Terminal").click()
            expect(page).to_have_url(documents_url)
            expect(terminal).to_be_visible()
            expect(terminal).to_contain_text("Total: 18.50 USD")

            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(banner).to_be_hidden()
            expect(terminal.get_by_text(
                "Scanned receipt-000.png: Merchant: Scanned receipt-000; "
                "Purchase date: 2026-03-19; Total: 18.50 USD",
                exact=True,
            )).to_be_visible()
            expect(terminal.locator(".terminal-warning .terminal-msg")).to_have_text(
                "REVIEW REQUIRED: Scanned receipt-001.pdf: Merchant: Scanned receipt-001; "
                "Total: 18.50 USD; Not found: purchase date"
            )
            expect(terminal).to_contain_text(
                "Receipt scan results: 2/2 scanned; 1 with all key fields; 1 missing key fields."
            )
            expect(terminal).to_contain_text("Receipt Rescan complete")
