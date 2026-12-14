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
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Semaphore
import pymupdf
from PIL import ExifTags, Image
import web.env_paths
root = Path(sys.argv[1])
web.env_paths.user_data_dir = lambda: root
import web.app as module
import browser_automation
from expense_lines_cache import (
    load_receipt_line_matches,
    save_analyses_snapshot,
    save_expense_lines_cache,
    save_receipt_line_matches,
    save_submitted_receipts,
)
from persistence.atomic_json import atomic_write_json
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

def scan(paths, *, on_status, cancel_check, on_start, on_each):
    results = []
    for path in paths:
        if cancel_check():
            break
        on_start(path)
        if not steps.acquire(timeout=30):
            raise TimeoutError("Test did not advance scan")
        if cancel_check():
            break
        receipt = Path(path)
        parsed = {"source_file": path, "vendor": f"Scanned {receipt.stem}", "total_amount": 18.50, "currency": "USD"}
        if receipt.suffix == ".png":
            parsed["receipt_date"] = "2026-03-19"
        elif sys.argv[11] in ("ride", "invoice"):
            import local_receipts
            parsed.update(receipt_date="", total_amount=None, currency="")
            local_receipts.verify_scanned_receipt(receipt, parsed, on_status)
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

def save_photo(image, path, capture):
    exif = Image.Exif()
    exif[ExifTags.Base.DateTimeOriginal] = capture
    image.save(path, exif=exif)

analyses = []
for i in range(int(sys.argv[3])):
    if i == 0:
        path = root / "receipt-000.png"
        save_photo(Image.new("RGB", (2400, 3600), "white"), path, "2026:03:20 09:30:00")
        added = datetime(2026, 8, 5, tzinfo=timezone.utc).timestamp()
        os.utime(path, (added, added))
    elif i == 1:
        path = root / "receipt-001.pdf"
        with pymupdf.open() as pdf:
            heading = "Détails du trajet\\n\\nvendredi 14 novembre 2025 à 11h50" if sys.argv[11] == "ride" else "Synthetic receipt"
            if sys.argv[11] == "invoice":
                heading = "Fecha de factura\\n14 de noviembre de 2025 a las 11:50"
            pdf.new_page(width=1200, height=1800).insert_text((72, 72), heading)
            pdf.save(path)
    else:
        path = root / f"receipt-{i:03d}.png"
        image.save(path)
    vendor = "Cafe" if i < 3 else "Hotel"
    analyses.append({"source_file": str(path), "vendor": f"{vendor} {i:03d}",
                     "total_amount": "12.50", "currency": "USD", "confidence": 0.99})
if analyses and (rotation := int(sys.argv[8])):
    analyses[0]["display_rotation_quarter_turns"] = rotation
if sys.argv[11] == "partial":
    analyses[0].update(printed_date="Mar 19 10:15 AM", date_month_day="03-19", date_basis="photo_year",
                       receipt_date="2026-03-19", date_source="transcription_unverified", transaction_canceled=True)
if sys.argv[10] == "translated":
    analyses[0].update(
        vendor='東京茶館 "本店" <西口>', vendor_english="Tokyo Tea House & West Exit Branch",
        line_items=[{"description": "チップ", "description_english": "Tip", "amount": 2.50}],
        purchase_facts=["緑茶 2杯"],
        purchase_fact_translations={"緑茶 2杯": "2 cups of green tea"},
    )
save_analyses_snapshot(root, analyses)
if sys.argv[6] == "suggested":
    atomic_write_json(module.svc._settings_path(), {"portal_expense_types": ["Meals"]})
    paths = [a["source_file"] for a in analyses]
    if count := int(sys.argv[12]):
        rows = [
            {"line_id": f"charge-{i}", "merchant_name": f"Travel charge {i:02d}",
             "transaction_date": f"2026-09-{i+1:02d}", "amount": "42.00"}
            for i in range(count)
        ]
        save_expense_lines_cache(root, rows)
        pdf = paths[1]
        save_receipt_line_matches(root, {
            **{row["line_id"]: {"decision": "no_match"} for row in rows},
            **{
                f"charge-{i}": {
                    "decision": "review", "review_receipts": [pdf], "suggestion_scores": {pdf: score},
                    "suggestion_reasons": {pdf: "Similar vendor"},
                    "suggestion_details": {"source_file": pdf, "suggested_expense_type": "Meals",
                                           "rich_description": "Meal while traveling"},
                }
                for i, score in [(4, 44), (9, 95)]
            },
        })
        report = module.svc.create_expense_report_group("Synthetic travel")
        module.svc.assign_transactions_to_report([row["line_id"] for row in rows], report.id)
    else:
        save_expense_lines_cache(root, [{"line_id": "suggested", "merchant_name": "Cafe card charge"}])
        save_receipt_line_matches(root, {"suggested": {
            "decision": "review", "review_receipts": paths,
            "suggestion_scores": {path: 82 - i for i, path in enumerate(paths)},
            "suggestion_details": {"source_file": paths[0], "suggested_expense_type": "Meals",
                                   "rich_description": "Two cappuccinos at the airport"},
        }})
if sys.argv[6] == "linked":
    atomic_write_json(module.svc._settings_path(), {"generate_rich_descriptions": False})
    save_expense_lines_cache(root, [
        {"line_id": "matched", "merchant_name": "Cafe card charge"},
        {"line_id": "used", "merchant_name": "Other card charge"},
    ])
    save_receipt_line_matches(root, {
        "matched": {
            "best_receipt": analyses[0]["source_file"], "confidence": 0.99,
            "rich_description": "Dinner with 3 entrees and two sides in Munich",
        },
    })
    save_submitted_receipts(root, {analyses[1]["source_file"]: {"line_id": "used"}})
if sys.argv[5] == "missing" or sys.argv[7] == "mixed":
    paths = [a["source_file"] for a in analyses]
    unreviewed = root / "unreviewed.png"
    if sys.argv[5] == "missing":
        Path(paths[0]).unlink()
    if sys.argv[7] == "mixed":
        save_photo(image, unreviewed, "2026:03:19 13:30:00")
    atomic_write_json(root / "state.json", {"receipt_paths": [*paths, str(unreviewed)]})
if sys.argv[4] != "select":
    def scan_openai(paths, model, key, **kwargs):
        kwargs["on_status"](f"OpenAI test scan with {model}")
        return scan(paths, **kwargs)
    browser_automation.analyze_receipts_with_llm = scan_openai
    if sys.argv[4] == "local":
        import local_qwen
        import local_receipts
        module.svc.save_settings(receipt_mode="local")
        local_qwen.local_qwen_supported = lambda: True
        local_qwen.local_qwen_installed = lambda app_dir: True
        local_receipts.read_receipt_details_locally = lambda *args: [
            {"expense_type": None, "description": "Coffee and toast at the cafe"},
        ]
        local_receipts.analyze_receipts_locally = lambda paths, app_dir, **kwargs: scan(paths, **kwargs)
    report = module.svc.create_expense_report_group("Synthetic travel")
    module.svc.assign_receipts_to_report([a["source_file"] for a in analyses], report.id)
    (root / "report-id").write_text(report.id)
else:
    module._run_background = lambda *args, **kwargs: object()
if sys.argv[9] == "hold-matching":
    from matching import pipeline
    real_match = pipeline.match_transactions_to_receipts

    def slow_match(*args, **kwargs):
        if not steps.acquire(timeout=30):
            raise TimeoutError("Test did not advance matching")
        return real_match(*args, **kwargs)

    pipeline.match_transactions_to_receipts = slow_match
if sys.argv[13] == "hold-rescan":
    save_receipt_line_matches(root, {})

    def rescan_selected(line_ids, *, on_status, ai):
        matches = load_receipt_line_matches(root)
        for index, lid in enumerate(sorted(line_ids)):
            if not steps.acquire(timeout=30):
                raise TimeoutError("Test did not advance selected matching")
            matches[lid] = {"best_receipt": analyses[index]["source_file"], "confidence": 0.92}
            save_receipt_line_matches(root, matches)
        return {"llm_updated": len(line_ids)}

    module.svc.rescan_lines_for_match = rescan_selected
module.ui.run(host="127.0.0.1", port=int(sys.argv[2]), show=False, reload=False)
"""


class DocumentsSelectionBrowserTests(unittest.TestCase):
    browser_name = "chromium"

    @contextmanager
    def _documents_page(
        self, *, count=_RECEIPT_COUNT, scan_mode=None, pending_previews=None, missing_originals=False,
        include_linked=False, include_unscanned=False, first_receipt_rotation=0, hold_matching=False,
        include_translations=False, partial_date=False, include_suggestions=False, extra_transactions=0, date_role="",
        hold_rescan=False,
    ):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            with open(Path(temp) / "server.log", "w+") as log:
                server = subprocess.Popen(
                    [
                        sys.executable, "-c", _SERVER, temp, str(port), str(count), scan_mode or "select",
                        "missing" if missing_originals else "available",
                        "suggested" if include_suggestions else "linked" if include_linked else "unlinked",
                        "mixed" if include_unscanned else "scanned",
                        str(first_receipt_rotation),
                        "hold-matching" if hold_matching else "match",
                        "translated" if include_translations else "untranslated",
                        date_role or ("partial" if partial_date else "complete"),
                        str(extra_transactions),
                        "hold-rescan" if hold_rescan else "rescan",
                    ],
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

    def test_translations_toggle_independently_without_opening_the_receipt_or_editing_the_scan(self):
        with self._documents_page(count=2, include_translations=True) as page:
            rows = page.locator(".receipt-card")
            row = rows.filter(has_text="receipt-000.png")
            original = '東京茶館 "本店" <西口>'
            english = "Tokyo Tea House & West Exit Branch"
            rail = page.locator(".detail-side-drawer")
            expect(row.get_by_text(english, exact=True)).to_be_visible()
            expect(rows.filter(has_text="receipt-001.pdf").get_by_role("button", name="Show original")).to_have_count(0)
            row.get_by_role("button", name="Show original").click()
            expect(row.get_by_text(original, exact=True)).to_be_visible()
            expect(rail).not_to_be_in_viewport()
            row.get_by_role("button", name="Show English").press("Enter")
            expect(row.get_by_text(english, exact=True)).to_be_visible()

            search = page.get_by_placeholder("Search receipts…")
            for query in ("West Exit Branch", "東京茶館"):
                search.fill(query)
                expect(rows).to_have_count(1)
                expect(row).to_be_visible()
                search.fill("")
                expect(rows).to_have_count(2)

            row.get_by_text(english, exact=True).click()
            vendor = rail.get_by_role("textbox", name="Vendor")
            expect(vendor).to_have_value(english)
            vendor_field = vendor.locator("xpath=ancestor::label")
            vendor_field.get_by_role("button", name="Show original").click()
            expect(vendor).to_have_value(original)

            item = rail.get_by_role("row").filter(has_text="Tip")
            item.get_by_role("button", name="Show original").click()
            expect(rail.get_by_text("チップ", exact=True)).to_be_visible()
            fact = rail.get_by_role("listitem").filter(has_text="2 cups of green tea")
            fact.get_by_role("button", name="Show original").click()
            expect(rail.get_by_text("緑茶 2杯", exact=True)).to_be_visible()
            expect(vendor).to_have_value(original)
            expect(row.get_by_text(english, exact=True)).to_be_visible()
            vendor_field.get_by_role("button", name="Show English").click()
            expect(vendor).to_have_value(english)

            page.reload(wait_until="domcontentloaded")
            expect(row.get_by_text(english, exact=True)).to_be_visible()
            row.get_by_role("button", name="Show original").click()
            expect(row.get_by_text(original, exact=True)).to_be_visible()

    def test_headers_align_with_receipt_cells(self):
        with self._documents_page(count=3, include_linked=True) as page:
            rows = page.locator(".receipt-card")
            expect(rows).to_have_count(3)
            statuses = ("Matched", "Used", "Unmatched")
            for index, status in enumerate(statuses):
                expect(rows.nth(index)).to_contain_text(status)

            select_all = page.get_by_role("checkbox", name="Select all receipts")
            headings = page.locator(".sortable-header")
            scroller = page.get_by_role("group", name="Receipt rows")
            names = ["Checkbox", *headings.all_text_contents()]
            content_lefts = """cells => cells.map(cell =>
                cell.getBoundingClientRect().left + parseFloat(getComputedStyle(cell).paddingLeft))"""
            for width in (1440, 640):
                page.set_viewport_size({"width": width, "height": 1000})
                if width == 640:
                    scroll_x = scroller.evaluate("el => { el.scrollLeft = el.scrollWidth; return el.scrollLeft; }")
                    self.assertGreater(scroll_x, 0)
                    expect(headings.filter(has_text="Status")).to_be_in_viewport(ratio=1)
                header_x = [select_all.locator(".q-checkbox__bg").bounding_box()["x"],
                            *headings.evaluate_all(content_lefts)]
                for index, status in enumerate(statuses):
                    row = rows.nth(index)
                    row_x = [row.locator(".q-checkbox__bg").bounding_box()["x"],
                             *row.locator(".receipt-cells > div").evaluate_all(content_lefts)]
                    with self.subTest(width=width, status=status):
                        for name, expected, actual in zip(names, header_x, row_x, strict=True):
                            self.assertAlmostEqual(expected, actual, delta=1, msg=f"{name} is misaligned")

    def test_receipt_headers_stick_during_vertical_and_horizontal_scroll(self):
        with self._documents_page(count=36) as page:
            page.set_viewport_size({"width": 840, "height": 540})
            table = page.get_by_role("region", name="Receipts table")
            rows = table.locator(".receipt-card")
            headings = table.locator(".receipt-list-header")
            select_all = table.get_by_role("checkbox", name="Select all receipts")
            toolbar = page.get_by_role("group", name="Document selection")
            expect(rows).to_have_count(36)

            page.evaluate("window.scrollTo(0, 1300)")
            scroll_y = page.evaluate("window.scrollY")
            self.assertGreater(scroll_y, 1000)
            expect(select_all).to_be_in_viewport(ratio=1)
            app_header = page.locator(".ea-header").bounding_box()
            app_bottom = app_header["y"] + app_header["height"]
            self.assertAlmostEqual(headings.bounding_box()["y"], app_bottom, delta=1)

            select_all.click()
            expect(toolbar.get_by_role("status")).to_have_text("36 selected")
            bounds = toolbar.bounding_box()
            self.assertAlmostEqual(bounds["y"], app_bottom, delta=1)
            self.assertAlmostEqual(headings.bounding_box()["y"], bounds["y"] + bounds["height"], delta=1)
            self.assertAlmostEqual(page.evaluate("window.scrollY"), scroll_y, delta=2)

            scroller = table.get_by_role("group", name="Receipt rows")
            scroll_x = scroller.evaluate("el => { el.scrollLeft = el.scrollWidth; return el.scrollLeft; }")
            self.assertGreater(scroll_x, 0)
            status = headings.get_by_text("Status", exact=True)
            expect(status).to_be_in_viewport(ratio=1)
            status_cell = rows.first.locator(".receipt-status")
            self.assertAlmostEqual(status.bounding_box()["x"], status_cell.bounding_box()["x"], delta=1)
            status.click()
            expect(headings.get_by_text("Status \u25b2")).to_be_in_viewport(ratio=1)

            select_all.focus()
            expect(select_all).to_be_in_viewport(ratio=1)
            page.wait_for_function("el => el.scrollLeft < 8", arg=scroller.element_handle())
            toolbar.get_by_role("button", name="Clear selection").click()
            expect(toolbar).to_be_hidden()
            self.assertAlmostEqual(headings.bounding_box()["y"], app_bottom, delta=1)

    def test_receipt_columns_stay_aligned_and_persist_independently_of_matching(self):
        with self._documents_page(count=3, include_linked=True) as page:
            table = page.get_by_role("region", name="Receipts table")
            header = table.locator('.receipt-list-header [data-ea-column="amount"]')
            cell = table.locator('.receipt-card [data-ea-column="amount"]').first
            preview = table.locator(".receipt-card .receipt-thumbnail").first
            control = page.get_by_role("button", name="Columns for Receipts")
            control.click()
            page.get_by_role("checkbox", name="Preview", exact=True).uncheck()
            expect(preview).to_be_hidden()
            page.keyboard.press("Escape")
            expect(control).to_be_focused()

            grip = table.get_by_role("separator", name="Resize Amount column")
            grip.scroll_into_view_if_needed()
            start = header.bounding_box()["width"]
            bounds = grip.bounding_box()
            x, y = bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x + 86, y, steps=4)
            page.mouse.up()
            width = round(start) + 86
            expect(grip).to_have_attribute("aria-valuenow", str(width))
            expect(header).to_have_text("Amount")

            page.reload()
            expect(preview).to_be_hidden()
            expect(grip).to_have_attribute("aria-valuenow", str(width))
            page.set_viewport_size({"width": 640, "height": 800})
            header_x, cell_x, cell_width = page.evaluate("""([header, cell]) => {
                const target = cell.getBoundingClientRect();
                return [header.getBoundingClientRect().x, target.x, target.width];
            }""", [header.element_handle(), cell.element_handle()])
            self.assertAlmostEqual(header_x, cell_x, delta=1)
            self.assertAlmostEqual(cell_width, width, delta=1)
            control.click()
            options = page.locator(".ea-column-options")
            bounds = options.bounding_box()
            footer = page.locator(".activity-footer").bounding_box()
            self.assertLessEqual(bounds["y"] + bounds["height"], footer["y"])
            page.get_by_role("button", name="Reset columns").click()
            expect(preview).to_be_visible()
            self.assertNotAlmostEqual(header.bounding_box()["width"], width, delta=1)

            page.set_viewport_size({"width": 1440, "height": 1000})
            page.goto("/matching")
            matches = page.get_by_role("region", name="Matches table")
            description = matches.get_by_text("Dinner with 3 entrees and two sides in Munich", exact=True)
            page.get_by_role("button", name="Columns for Matches").click()
            page.get_by_role("checkbox", name="Description", exact=True).uncheck()
            page.get_by_role("checkbox", name="Amount (USD)", exact=True).uncheck()
            expect(matches.locator(".ea-column-head [data-ea-column=currency]")).to_be_visible()
            expect(description).to_be_hidden()
            page.get_by_placeholder("Search matches…").fill("Cafe card")
            expect(matches.get_by_text("1 of 2 matches")).to_be_visible()
            expect(description).to_be_hidden()
            page.goto("/documents")
            expect(preview).to_be_visible()
            expect(header).to_be_visible()

    def test_itemized_receipt_columns_can_be_changed_without_hiding_the_last_one(self):
        with self._documents_page(count=2, include_translations=True) as page:
            page.get_by_text("Tokyo Tea House & West Exit Branch", exact=True).click()
            rail = page.get_by_role("complementary", name="Receipt preview")
            item = rail.get_by_role("row").filter(has_text="Tip")
            expect(item.get_by_text("USD 2.5", exact=True)).to_be_visible()
            rail.get_by_role("button", name="Columns for Itemized expenses").click()
            rail.get_by_role("checkbox", name="Amount", exact=True).uncheck()
            expect(rail.get_by_role("checkbox", name="Description", exact=True)).to_be_disabled()
            expect(item.get_by_text("USD 2.5", exact=True)).to_be_hidden()
            expect(item.get_by_text("Tip", exact=True)).to_be_visible()
            rail.get_by_role("button", name="Reset columns").click()
            expect(item.get_by_text("USD 2.5", exact=True)).to_be_visible()

    def test_ride_date_in_saved_row_preview_and_activity_after_rescan(self):
        self._check_date_suggestion("ride", "Ride date")

    def test_invoice_date_in_saved_row_preview_and_activity_after_rescan(self):
        self._check_date_suggestion("invoice", "Invoice date")

    def _check_date_suggestion(self, role, badge):
        with self._documents_page(count=2, date_role=role, scan_mode="local") as page:
            row = page.locator(".receipt-card").filter(has_text="receipt-001.pdf")
            cell = row.locator('[data-ea-column="date"]')
            expect(cell).to_contain_text("2025-11-14")
            expect(cell).to_contain_text(badge)
            row.locator(".receipt-vendor").click()
            rail = page.get_by_role("complementary", name="Receipt preview")
            field = rail.get_by_label("Purchase date")
            expect(field).to_have_value("2025-11-14")
            expect(rail.get_by_text("Confirm when you paid.", exact=False)).to_be_visible()
            rail.get_by_role("button", name="Rescan", exact=True).click()
            page.get_by_role("button", name="Continue with Qwen", exact=True).click()
            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(page.locator("#terminal-content")).to_contain_text("Purchase date: 2025-11-14")
            expect(row).to_contain_text("Scanned receipt-001")
            expect(cell).to_contain_text("2025-11-14")
            expect(field).to_have_value("2025-11-14")
            rail.get_by_role("button", name="Confirm date").click()
            expect(cell).to_have_text("2025-11-14")
            page.reload()
            expect(cell).to_have_text("2025-11-14")

    def test_confirm_estimated_year_preserves_cancellation_and_capture(self):
        with self._documents_page(count=1, partial_date=True) as page:
            row = page.locator(".receipt-card").filter(has_text="receipt-000.png")
            expect(row.get_by_text("Year estimated")).to_be_visible()
            row.locator(".receipt-vendor").click()
            rail = page.locator(".detail-side-drawer")
            expect(rail.get_by_label("Purchase date")).to_have_value("2026-03-19")
            expect(rail.get_by_text("Marked canceled.", exact=False)).to_be_visible()
            rail.get_by_role("button", name="Confirm date").click()
            expect(row.get_by_text("Year estimated")).to_have_count(0)
            expect(row.locator('[data-ea-column="date"]')).to_have_text("2026-03-19")
            expect(row.locator(".receipt-taken")).to_have_text("2026-03-20")
            expect(row.get_by_text("Canceled")).to_be_visible()

    def test_scanned_column_shows_scan_state_and_sorts_both_ways(self):
        with self._documents_page(count=2, include_unscanned=True) as page:
            rows = page.locator(".receipt-card")
            header = page.locator(".sortable-header").filter(has_text=re.compile(r"^Scanned"))
            expect(header).to_have_text("Scanned")
            for filename in ("receipt-000.png", "receipt-001.pdf"):
                row = rows.filter(has_text=filename)
                check = row.get_by_role("img", name="Scanned", exact=True)
                expect(check).to_be_visible()
                thumbnail = row.locator(".receipt-thumbnail").bounding_box()
                vendor = row.locator(".receipt-vendor").bounding_box()
                check_bounds = check.bounding_box()
                self.assertGreaterEqual(check_bounds["x"], thumbnail["x"] + thumbnail["width"])
                self.assertLess(check_bounds["x"] + check_bounds["width"], vendor["x"])
                expect(row.get_by_role("checkbox")).not_to_be_checked()
            unscanned = rows.filter(has_text="unreviewed.png")
            expect(unscanned.get_by_role("img", name="Not scanned", exact=True)).to_be_visible()

            header.click()
            expect(rows).to_contain_text(["unreviewed.png", "receipt-000.png", "receipt-001.pdf"])
            header.click()
            expect(rows).to_contain_text(["receipt-000.png", "receipt-001.pdf", "unreviewed.png"])

    def test_taken_column_uses_original_metadata_and_sorts_unscanned_photos(self):
        with self._documents_page(count=2, include_unscanned=True) as page:
            rows = page.locator(".receipt-card")
            header = page.locator(".receipt-list-header")
            expect(header.locator(".receipt-added + .receipt-taken")).to_have_text("Taken")
            scanned = rows.filter(has_text="receipt-000.png")
            expect(scanned.locator(".receipt-added")).to_have_text("2026-08-05")
            expect(scanned.locator(".receipt-taken")).to_have_text("2026-03-20")
            expect(rows.filter(has_text="unreviewed.png").locator(".receipt-taken")).to_have_text("2026-03-19")
            expect(rows.filter(has_text="receipt-001.pdf").locator(".receipt-taken")).to_have_text("\u2014")

            header.locator(".receipt-taken").click()
            expect(rows).to_contain_text(["receipt-001.pdf", "unreviewed.png", "receipt-000.png"])
            header.locator(".receipt-taken").click()
            expect(rows).to_contain_text(["receipt-000.png", "unreviewed.png", "receipt-001.pdf"])
            page.get_by_placeholder("Search receipts\u2026").fill("2026-03-19")
            expect(rows).to_contain_text(["unreviewed.png"])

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

    def test_activity_footer_covers_the_bottom_and_leaves_the_last_receipt_reachable(self):
        with self._documents_page(count=36) as page:
            page.set_viewport_size({"width": 1280, "height": 700})
            footer = page.locator(".activity-footer")
            rows = page.locator(".receipt-card")
            activity = footer.get_by_role("button", name="Activity", exact=True)
            updates = page.get_by_role("region", name="Activity updates", include_hidden=True)
            grip = footer.get_by_role("separator", name="Resize activity panel")

            def check_dock():
                page.wait_for_function("""() => {
                    const footer = document.querySelector(".activity-footer").getBoundingClientRect();
                    const workspace = document.querySelector(".detail-workspace-shell").getBoundingClientRect();
                    const page = getComputedStyle(document.querySelector(".q-page-container"));
                    return Math.abs(footer.left - workspace.left) < 1
                        && Math.abs(footer.right - workspace.right) < 1
                        && Math.abs(footer.bottom - document.documentElement.clientHeight) < 1
                        && Math.abs(footer.height - parseFloat(page.paddingBottom)) < 1;
                }""")
                page.evaluate("window.scrollTo(0, document.scrollingElement.scrollHeight)")
                self.assertTrue(footer.evaluate("""element => {
                    const {left, width, bottom} = element.getBoundingClientRect();
                    return getComputedStyle(element).backgroundColor.startsWith("rgb(")
                        && element.contains(document.elementFromPoint(left + width / 2, bottom - 1));
                }"""))
                row, dock = rows.last.bounding_box(), footer.bounding_box()
                self.assertGreaterEqual(row["y"], 0)
                self.assertLessEqual(row["y"] + row["height"], dock["y"])

            expect(rows).to_have_count(36)
            expect(activity).to_have_attribute("aria-expanded", "false")
            expect(activity).to_be_enabled()
            expect(updates).to_be_hidden()
            check_dock()
            activity.press("Enter")
            expect(activity).to_have_attribute("aria-expanded", "true")
            expect(updates.get_by_text("No updates to show")).to_be_visible()
            expect(footer.get_by_role("button", name="Copy log")).to_be_disabled()
            check_dock()
            expect(grip).to_have_attribute("aria-valuenow", re.compile(r"\d+"))
            size = grip.get_attribute("aria-valuenow")
            grip.press("ArrowUp")
            expect(grip).not_to_have_attribute("aria-valuenow", size)
            self.assertGreater(int(grip.get_attribute("aria-valuenow")), int(size))
            check_dock()

            page.set_viewport_size({"width": 390, "height": 640})
            page.wait_for_function("document.querySelector('.activity-footer').getBoundingClientRect().left === 0")
            check_dock()
            activity.press("Space")
            expect(updates).to_be_hidden()
            check_dock()

    def test_activity_footer_and_updates_use_the_current_app_theme(self):
        with self._documents_page(count=2) as page:
            footer = page.locator(".activity-footer")
            updates = page.get_by_role("region", name="Activity updates")
            theme = page.get_by_title("Switch theme")
            expect(page.locator("html")).to_have_class(re.compile(r"\bea-view-ready\b"))
            footer.get_by_role("button", name="Activity", exact=True).click()
            expect(updates).to_be_visible()

            theme.click()
            page.locator("#ea-theme-item-light").click()
            expect(page.locator("html")).not_to_have_class(re.compile(r"\bea-dark\b"))
            light_colors = [item.evaluate("el => getComputedStyle(el).backgroundColor") for item in (footer, updates)]
            theme.click()
            page.locator("#ea-theme-item-dark").click()
            expect(page.locator("html")).to_have_class(re.compile(r"\bea-dark\b"))
            for item, light in zip((footer, updates), light_colors, strict=True):
                self.assertNotEqual(item.evaluate("el => getComputedStyle(el).backgroundColor"), light)
            expect(updates.get_by_text("No updates to show")).to_be_visible()

    def test_right_rail_image_zooms_and_pans_in_place(self):
        with self._documents_page(count=2, first_receipt_rotation=1) as page:
            page.get_by_text("Cafe 000", exact=True).click()
            drawer = page.locator(".detail-side-drawer")
            image = drawer.locator("img")
            expect(image).to_have_js_property("naturalWidth", 2400)
            viewport = drawer.locator(".receipt-preview-viewport")
            viewport.hover()
            frame = viewport.bounding_box()
            fit = image.bounding_box()
            self.assertAlmostEqual(fit["width"] / fit["height"], 1.5, delta=0.02)
            self.assertLessEqual(fit["width"], frame["width"] + 1)
            self.assertLessEqual(fit["height"], frame["height"] + 1)

            x = frame["x"] + frame["width"] / 2 - 36
            y = frame["y"] + frame["height"] / 2

            def wheel(dx, dy, zoom=False):
                    return viewport.evaluate("""(node, [x, y, dx, dy, zoom]) => !node.dispatchEvent(
                        new WheelEvent("wheel", {clientX: x, clientY: y, deltaX: dx, deltaY: dy,
                            ctrlKey: zoom, bubbles: true, cancelable: true})
                    )""", [x, y, dx, dy, zoom])

            self.assertFalse(wheel(0, 40), "At fit, scrolling should reach the rail")
            self.assertTrue(wheel(0, -120, zoom=True))
            zoomed = image.bounding_box()
            self.assertGreater(zoomed["width"], fit["width"] * 1.5)
            self.assertAlmostEqual(
                    (x - zoomed["x"]) / zoomed["width"], (x - fit["x"]) / fit["width"], delta=0.01,
            )

            self.assertTrue(wheel(32, 18))
            panned = image.bounding_box()
            self.assertAlmostEqual(panned["x"], zoomed["x"] - 32, delta=1)
            self.assertAlmostEqual(panned["y"], zoomed["y"] - 18, delta=1)
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x + 24, y + 16, steps=4)
            page.mouse.up()
            dragged = image.bounding_box()
            self.assertAlmostEqual(dragged["x"], panned["x"] + 24, delta=1)
            self.assertAlmostEqual(dragged["y"], panned["y"] + 16, delta=1)

            self.assertTrue(wheel(2000, 2000))
            edge = image.bounding_box()
            self.assertAlmostEqual(edge["x"] + edge["width"], frame["x"] + frame["width"], delta=1)
            self.assertAlmostEqual(edge["y"] + edge["height"], frame["y"] + frame["height"], delta=1)
            self.assertFalse(wheel(0, 40), "The rail should scroll once the image reaches its edge")
            page.mouse.dblclick(x, y)
            self.assertAlmostEqual(image.bounding_box()["width"], fit["width"], delta=1)
            expect(page.get_by_role("dialog")).to_have_count(0)
            expect(drawer.get_by_label("Vendor", exact=True)).to_have_value("Cafe 000")

    def test_right_rail_pdf_handles_webkit_pinch_and_keeps_full_viewer_available(self):
        with self._documents_page(count=2) as page:
            page.get_by_text("Cafe 001", exact=True).click()
            drawer = page.locator(".detail-side-drawer")
            viewport = drawer.locator(".receipt-preview-viewport")
            image = viewport.locator("img")
            expect(image).to_have_js_property("naturalWidth", 1200)
            viewport.hover()
            fit = image.bounding_box()
            self.assertTrue(viewport.evaluate("""node => [
                    ["gesturestart", 1], ["gesturechange", 2.4], ["gestureend", 2.4]
            ].every(([type, scale]) => !node.dispatchEvent(
                    Object.assign(new Event(type, {bubbles: true, cancelable: true}), {scale})
            ))"""))
            self.assertAlmostEqual(image.bounding_box()["height"] / fit["height"], 2.4, delta=0.02)
            expect(page.get_by_role("dialog")).to_have_count(0)

            drawer.get_by_role("button", name="Fit receipt", exact=True).press("Enter")
            self.assertAlmostEqual(image.bounding_box()["height"], fit["height"], delta=1)
            drawer.get_by_role("button", name="Zoom in", exact=True).press("Enter")
            self.assertGreater(image.bounding_box()["height"], fit["height"])
            drawer.get_by_role("button", name="Open full receipt viewer", exact=True).click()
            expect(page.get_by_role("dialog")).to_be_visible()

    def test_right_rail_touchscreen_pinches_and_pans(self):
        if self.browser_name != "chromium":
            self.skipTest("Touch input in this test uses Chromium's input protocol")
        with self._documents_page(count=1) as page:
            page.get_by_text("Cafe 000", exact=True).click()
            viewport = page.locator(".detail-side-drawer .receipt-preview-viewport")
            image = viewport.locator("img")
            expect(image).to_have_js_property("naturalWidth", 2400)
            viewport.hover()
            frame = viewport.bounding_box()
            fit = image.bounding_box()
            x = frame["x"] + frame["width"] / 2
            y = frame["y"] + frame["height"] / 2
            device = page.context.new_cdp_session(page)
            device.send("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 2})

            def touch(kind, *points):
                    device.send("Input.dispatchTouchEvent", {
                        "type": kind,
                        "touchPoints": [{"x": px, "y": py, "id": i} for i, (px, py) in enumerate(points)],
                    })

            # The zoomed portrait must overflow the wider rail on both axes.
            pinch_radius = 120
            pan_dx, pan_dy = 16, 20
            touch("touchStart", (x - 24, y), (x + 24, y))
            touch("touchMove", (x - pinch_radius, y), (x + pinch_radius, y))
            zoomed = image.bounding_box()
            self.assertGreater(zoomed["height"], fit["height"] * 2)
            self.assertLessEqual(zoomed["x"] + pan_dx, frame["x"])
            self.assertLessEqual(zoomed["y"] + pan_dy, frame["y"])
            touch("touchMove", (x - pinch_radius + pan_dx, y + pan_dy), (x + pinch_radius + pan_dx, y + pan_dy))
            touch("touchEnd")
            panned = image.bounding_box()
            self.assertAlmostEqual(panned["x"], zoomed["x"] + pan_dx, delta=2)
            self.assertAlmostEqual(panned["y"], zoomed["y"] + pan_dy, delta=2)
            expect(page.get_by_role("dialog")).to_have_count(0)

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

    def _assert_full_width_detail_rail(self, page):
        rail = page.locator(".detail-side-drawer")
        expect(rail).to_be_in_viewport(ratio=0.99)
        rail_bounds = rail.bounding_box()
        panel_bounds = rail.locator(".detail-panel").bounding_box()
        scroller = rail.locator(".detail-rail-scroll")
        self.assertAlmostEqual(scroller.bounding_box()["width"], rail_bounds["width"], delta=1)
        self.assertAlmostEqual(panel_bounds["x"], rail_bounds["x"], delta=1)
        self.assertAlmostEqual(panel_bounds["width"], scroller.evaluate("element => element.clientWidth"), delta=1)
        return rail

    def test_document_detail_rail_aligns_sections_and_keeps_close_in_view(self):
        with self._documents_page(count=3) as page:
            page.set_viewport_size({"width": 1440, "height": 480})
            page.get_by_text("Cafe 000", exact=True).click()
            rail = self._assert_full_width_detail_rail(page)
            heading = rail.get_by_role("heading", name="Receipt preview")
            vendor = rail.locator(".detail-panel-header .q-field").first.bounding_box()
            body_left, body_width = rail.locator(".detail-panel-body").evaluate("""element => {
                const bounds = element.getBoundingClientRect();
                const style = getComputedStyle(element);
                const left = parseFloat(style.paddingLeft);
                return [bounds.left + left, bounds.width - left - parseFloat(style.paddingRight)];
            }""")
            self.assertAlmostEqual(vendor["x"], heading.bounding_box()["x"], delta=1)
            self.assertAlmostEqual(vendor["x"], body_left, delta=1)
            self.assertAlmostEqual(vendor["width"], body_width, delta=1)

            scroller = rail.locator(".detail-rail-scroll")
            scroller.evaluate("element => { element.scrollTop = element.scrollHeight; }")
            self.assertGreater(scroller.evaluate("element => element.scrollTop"), 40)
            expect(rail.get_by_role("button", name="Open Viewer")).to_be_in_viewport(ratio=1)
            expect(heading).to_be_in_viewport(ratio=1)
            rail.get_by_role("button", name="Close panel").click()
            expect(rail).not_to_be_in_viewport()

    def test_document_splitter_reflows_table_without_creating_page_overflow(self):
        with self._documents_page(count=3) as page:
            table = page.get_by_role("region", name="Receipts table")
            workspace = page.locator(".detail-workspace")
            page.set_viewport_size({"width": 1820, "height": 800})
            bounds = workspace.bounding_box()
            self.assertLessEqual(table.bounding_box()["x"] - bounds["x"], 24)
            self.assertGreaterEqual(table.bounding_box()["width"], bounds["width"] - 48)

            page.set_viewport_size({"width": 1180, "height": 800})
            closed_width = table.bounding_box()["width"]
            page.get_by_text("Cafe 000", exact=True).click()
            rail = self._assert_full_width_detail_rail(page)
            grip = rail.get_by_role("separator", name="Resize detail panel")
            expect(grip).to_have_attribute("aria-valuenow", re.compile(r"\d+"))
            width = int(grip.get_attribute("aria-valuenow"))
            self.assertAlmostEqual(table.bounding_box()["width"], closed_width - width, delta=1)

            handle = grip.bounding_box()
            x, y = handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x - 48, y, steps=4)
            page.mouse.up()
            expect(grip).to_have_attribute("aria-valuenow", str(width + 48))
            grip.press("ArrowRight")
            expect(grip).to_have_attribute("aria-valuenow", str(width + 24))

            grip.press("End")
            max_width = int(grip.get_attribute("aria-valuemax"))
            expect(grip).to_have_attribute("aria-valuenow", str(max_width))
            bounds = table.bounding_box()
            self.assertAlmostEqual(bounds["width"], closed_width - max_width, delta=1)
            self.assertLessEqual(bounds["x"] + bounds["width"], rail.bounding_box()["x"])
            scroller = table.get_by_role("group", name="Receipt rows")
            self.assertTrue(scroller.evaluate("element => element.scrollWidth > element.clientWidth"))
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth"))
            scroller.evaluate("element => { element.scrollLeft = element.scrollWidth; }")
            expect(table.get_by_text("Status", exact=True)).to_be_in_viewport(ratio=1)

            grip.press("Home")
            expect(grip).to_have_attribute("aria-valuenow", grip.get_attribute("aria-valuemin"))
            rail.get_by_role("button", name="Close panel").click()
            expect(rail).to_be_hidden()
            self.assertAlmostEqual(table.bounding_box()["width"], closed_width, delta=1)

    def test_narrow_documents_open_and_close_details_without_moving_the_list(self):
        with self._documents_page(count=36) as page:
            page.set_viewport_size({"width": 640, "height": 640})
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("window.did_handshake === true")
            target = page.get_by_text("Hotel 025", exact=True)
            table = page.get_by_role("region", name="Receipts table")
            scroller = table.get_by_role("group", name="Receipt rows")
            target.evaluate("node => window.scrollBy(0, node.getBoundingClientRect().top - 210)")
            scroll_x = scroller.evaluate("node => { node.scrollLeft = 24; return node.scrollLeft; }")
            scroll = page.evaluate("scrollY")
            self.assertGreater(scroll, 1000)
            self.assertGreater(scroll_x, 0)
            row_y = target.bounding_box()["y"]
            table_width = table.bounding_box()["width"]
            target.click()

            rail = self._assert_full_width_detail_rail(page)
            expect(rail.locator(".detail-rail-resize")).to_be_hidden()
            expect(rail.get_by_label("Vendor", exact=True)).to_have_value("Hotel 025")
            self.assertAlmostEqual(page.evaluate("scrollY"), scroll, delta=2)
            self.assertAlmostEqual(target.bounding_box()["y"], row_y, delta=2)
            self.assertEqual(table.bounding_box()["width"], table_width)
            self.assertEqual(scroller.evaluate("node => node.scrollLeft"), scroll_x)
            rail.get_by_role("button", name="Close panel").click()
            expect(rail).to_be_hidden()
            expect(target).to_be_in_viewport()
            expect(scroller).to_be_focused()
            self.assertAlmostEqual(page.evaluate("scrollY"), scroll, delta=2)
            self.assertAlmostEqual(target.bounding_box()["y"], row_y, delta=2)
            self.assertEqual(scroller.evaluate("node => node.scrollLeft"), scroll_x)

    def test_matching_previews_each_suggested_photo_and_pdf_inline(self):
        with self._documents_page(count=4, include_suggestions=True, first_receipt_rotation=1) as page:
            page.goto("/matching?line=suggested")
            rail = self._assert_full_width_detail_rail(page)
            expect(rail.get_by_text("Suggested receipts", exact=True)).to_be_visible()
            previews = rail.locator(".match-receipt-preview")
            expect(previews).to_have_count(4)
            for i, width in enumerate((2400, 1200, 20, 20)):
                frame = previews.nth(i)
                frame.scroll_into_view_if_needed()
                image = frame.locator("img")
                expect(image).to_be_visible()
                expect(image).to_have_js_property("naturalWidth", width)
                self.assertIn(f"receipt-{i:03d}", image.get_attribute("src"))
                if i == 0:
                    expect(image).to_have_attribute("style", re.compile("rotate\\(90deg\\)"))
            expect(page.get_by_role("dialog")).to_have_count(0)
            previews.nth(1).get_by_role("button", name="Open full receipt viewer").click()
            expect(page.get_by_role("dialog")).to_be_visible()
            expect(page.get_by_role("dialog").get_by_text("Cafe 001", exact=True)).to_be_visible()

    def test_suggestion_uses_matched_row_layout_and_shows_provisional_details(self):
        with self._documents_page(count=2, include_suggestions=True) as page:
            page.goto("/matching")
            row = page.locator(".match-grid").filter(has_text="Cafe card charge")
            expect(row.locator(".confidence-badge.badge-medium")).to_have_text("82% Medium")
            expect(row.locator(".status-dot-medium")).to_be_visible()
            expect(row.locator("[data-ea-column=type]")).to_have_text("Meals")
            expect(row.locator("[data-ea-column=description]")).to_have_text("Two cappuccinos at the airport")
            cell = row.locator(".match-receipt-cell")
            expect(cell.get_by_role("img", name="Scanned", exact=True)).to_have_count(0)
            expect(cell.locator(".receipt-thumbnail img")).to_have_attribute("src", re.compile(r"receipt-000.png.*thumbnail=true"))
            expect(cell).to_contain_text("Cafe 000")
            expect(row).not_to_contain_text("/100")
            page.get_by_placeholder("Search matches…").fill("cappuccinos")
            row.get_by_text("Cafe card charge").click()
            rail = page.locator(".detail-side-drawer")
            expect(rail.get_by_text("Suggested receipt · Not linked", exact=True)).to_be_visible()
            expect(rail.get_by_role("combobox", name="Expense type")).to_have_value("Meals")
            expect(rail.get_by_role("textbox", name="Description")).to_have_value("Two cappuccinos at the airport")
            expect(rail.get_by_role("button", name="Accept", exact=True)).to_have_count(0)

    def test_switching_pdf_suggestions_keeps_match_rows_in_place(self):
        with self._documents_page(count=2, include_suggestions=True, extra_transactions=25) as page:
            page.set_viewport_size({"width": 1240, "height": 700})
            page.goto("/matching")
            page.locator(".report-header-bar").get_by_role("combobox").click()
            page.get_by_role("option", name=re.compile("Synthetic travel")).click()
            page.wait_for_url(re.compile(r"/matching\?report="))
            table = page.get_by_role("region", name="Matches table")
            table.get_by_text("Date", exact=True).click()
            expect(table.get_by_text("Date ▲", exact=True)).to_be_visible()
            toolbar = page.get_by_role("group", name="Matching selection")
            rail = page.get_by_role("complementary", name="Match details")
            first = table.locator(".match-grid").filter(has_text="Travel charge 04")
            second = table.locator(".match-grid").filter(has_text="Travel charge 09")
            row_id = first.get_attribute("id")
            first.get_by_text("Travel charge 04", exact=True).click()
            expect(rail.get_by_text("Travel charge 04", exact=True)).to_be_visible()
            preview = rail.locator(".match-receipt-preview img")
            expect(preview).to_have_js_property("naturalWidth", 1200)
            first.evaluate("node => window.scrollBy(0, node.getBoundingClientRect().top - 270)")
            scroll_x = table.evaluate("element => { element.scrollLeft = 40; return element.scrollLeft; }")
            scroll_y = page.evaluate("scrollY")
            self.assertGreater(scroll_x, 0)
            self.assertGreater(scroll_y, 200)
            toolbar_id = toolbar.get_attribute("id")
            row_y = second.bounding_box()["y"]

            for previous, current, merchant, score in (
                (first, second, "Travel charge 09", "95% High"),
                (second, first, "Travel charge 04", "44% Low"),
            ):
                cell = current.get_by_text(merchant, exact=True)
                box = cell.bounding_box()
                page.mouse.click(box["x"] + 12, box["y"] + box["height"] / 2)
                expect(rail.get_by_text(merchant, exact=True)).to_be_visible()
                expect(rail.get_by_text(score, exact=True).first).to_be_visible()
                expect(preview).to_have_js_property("naturalWidth", 1200)
                expect(current.get_by_role("checkbox")).to_be_checked()
                expect(previous.get_by_role("checkbox")).not_to_be_checked()
                expect(toolbar).to_contain_text("1 selected")
                self.assertAlmostEqual(page.evaluate("scrollY"), scroll_y, delta=2)
                self.assertEqual(table.evaluate("element => element.scrollLeft"), scroll_x)
                self.assertAlmostEqual(second.bounding_box()["y"], row_y, delta=2)
                self.assertEqual(first.get_attribute("id"), row_id)
                self.assertEqual(toolbar.get_attribute("id"), toolbar_id)

    def test_matching_rescan_updates_rows_in_place_and_clears_stale_sort(self):
        with self._documents_page(
            count=2, scan_mode="local", include_suggestions=True, extra_transactions=25, hold_rescan=True,
        ) as page:
            page.set_viewport_size({"width": 1080, "height": 740})
            page.goto("/matching")
            table = page.get_by_role("region", name="Matches table")
            match_header = table.locator(".ea-column-head [data-ea-column=match]")
            match_header.click()
            expect(match_header).to_have_text("Match \u25b2")
            rows = table.locator(".match-grid:not(.ea-column-head)")
            merchants = rows.locator("[data-ea-column=merchant]")
            original_order = merchants.all_text_contents()
            first = rows.filter(has_text="Travel charge 12")
            second = rows.filter(has_text="Travel charge 15")
            row_id = first.get_attribute("id")
            checkbox_id = first.get_by_role("checkbox").get_attribute("id")
            for row in (first, second):
                expect(row.locator("[data-ea-column=match]")).to_have_text("Not scanned")
                row.get_by_role("checkbox").click()
            page.get_by_role("button", name="Rescan selected", exact=True).click()
            page.get_by_role("button", name="Continue with Qwen", exact=True).click()
            banner = page.get_by_role("region", name="Background activity")
            expect(banner).to_be_visible()
            second.evaluate("node => window.scrollBy(0, node.getBoundingClientRect().top - 340)")
            self.assertGreater(page.evaluate("scrollY"), 350)
            scroll_x = table.evaluate("el => { el.scrollLeft = 40; return el.scrollLeft; }")
            self.assertGreater(scroll_x, 0)
            anchor_y = second.bounding_box()["y"]

            for row in (first, second):
                self.assertTrue(page.request.post("/test/advance-scan").ok)
                expect(row.locator("[data-ea-column=match]")).to_have_text("92% High")
                expect(merchants).to_have_text(original_order)
                expect(match_header).to_have_text("Match")
                expect(first).to_have_attribute("id", row_id)
                expect(first.get_by_role("checkbox")).to_have_attribute("id", checkbox_id)
                expect(row.get_by_role("checkbox")).to_be_checked()
                self.assertAlmostEqual(second.bounding_box()["y"], anchor_y, delta=2)
                self.assertEqual(table.evaluate("el => el.scrollLeft"), scroll_x)
            expect(banner).to_be_hidden()
            expect(page.get_by_role("group", name="Matching selection")).to_contain_text("2 selected")

            match_header.click()
            expect(match_header).to_have_text("Match \u25b2")
            self.assertEqual(merchants.all_text_contents()[-2:], ["Travel charge 12", "Travel charge 15"])

    def test_approving_a_suggestion_and_marking_missing_keep_the_view_in_place(self):
        with self._documents_page(count=2, include_suggestions=True, extra_transactions=25) as page:
            page.set_viewport_size({"width": 1240, "height": 700})
            page.goto("/matching?line=charge-9")
            page.wait_for_function(
                "window.did_handshake && document.documentElement.style.getPropertyValue('--table-sticky-top')"
            )
            table = page.get_by_role("region", name="Matches table")
            rail = page.get_by_role("complementary", name="Match details")
            selected = table.locator(".match-grid").filter(has_text="Travel charge 09")
            neighbor = table.get_by_text("Travel charge 10", exact=True)
            toolbar = page.get_by_role("group", name="Matching selection")
            expect(rail.get_by_text("Suggested receipt · Not linked", exact=True)).to_be_visible()
            selected.evaluate("node => window.scrollBy(0, node.getBoundingClientRect().top - 300)")
            scroll_x = table.evaluate("node => { node.scrollLeft = 40; return node.scrollLeft; }")
            self.assertGreater(scroll_x, 0)
            self.assertGreater(page.evaluate("scrollY"), 350)
            selected_y = selected.bounding_box()["y"]
            neighbor_id = neighbor.get_attribute("id")
            self.assertLess(neighbor.bounding_box()["y"], 600)

            for action, result in (
                ("Approve selected", "Accepted"),
                ("Mark selected as receipt missing", "Undo Receipt Missing"),
                ("Undo receipt missing", "Receipt Missing"),
            ):
                button = toolbar.get_by_role("button", name=action, exact=True)
                expect(button).to_be_in_viewport(ratio=1)
                box = button.bounding_box()
                page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                expect(rail.get_by_role("button", name=result, exact=True)).to_be_visible()
                self.assertAlmostEqual(selected.bounding_box()["y"], selected_y, delta=2, msg=action)
                self.assertEqual(table.evaluate("node => node.scrollLeft"), scroll_x, action)
                self.assertEqual(neighbor.get_attribute("id"), neighbor_id, action)

    def test_mark_missing_in_filtered_queue_keeps_other_visible_rows_in_place(self):
        with self._documents_page(count=2, include_suggestions=True, extra_transactions=25) as page:
            page.set_viewport_size({"width": 1240, "height": 700})
            page.goto("/matching?filter=missing")
            page.wait_for_function(
                "window.did_handshake && document.documentElement.style.getPropertyValue('--table-sticky-top')"
            )
            table = page.get_by_role("region", name="Matches table")
            row = table.locator(".match-grid").filter(has_text="Travel charge 09")
            neighbor = table.get_by_text("Travel charge 10", exact=True)
            row.evaluate("node => window.scrollBy(0, node.getBoundingClientRect().top - 270)")
            row.get_by_role("checkbox").click()
            toolbar = page.get_by_role("group", name="Matching selection")
            expect(toolbar).to_contain_text("1 selected")
            row.evaluate("""node => {
                const top = document.querySelector('.table-selection-slot').getBoundingClientRect().bottom;
                window.scrollBy(0, node.getBoundingClientRect().bottom - top + 8);
            }""")
            neighbor_y = neighbor.bounding_box()["y"]
            self.assertGreater(page.evaluate("scrollY"), 350)
            toolbar.get_by_role("button", name="Mark selected as receipt missing").click()
            expect(row).to_have_count(0)
            expect(page.get_by_role("button", name="No Receipt Link (24)")).to_be_visible()
            self.assertAlmostEqual(neighbor.bounding_box()["y"], neighbor_y, delta=2)
            self.assertGreater(page.evaluate("scrollY"), 350)

    def test_matching_uses_a_header_toolbar_and_keeps_the_rail_for_previews(self):
        with self._documents_page(count=3, include_linked=True) as page:
            page.goto("/matching?line=matched")
            rail = self._assert_full_width_detail_rail(page)
            expect(rail.get_by_role("button", name="Accept", exact=True)).to_be_visible()
            table = page.get_by_role("region", name="Matches table")
            table_width = table.bounding_box()["width"]
            preview = rail.locator(".match-receipt-preview")
            preview_id = preview.get_attribute("id")
            page.wait_for_function("document.querySelector('.match-receipt-preview .receipt-preview-viewport')?.receiptPreview")
            preview.locator(".receipt-preview-viewport").evaluate("element => element.receiptPreview.zoom(2)")
            normal_width = rail.bounding_box()["width"]
            rail.get_by_role("button", name="Widen panel").click()
            expect(rail.get_by_role("button", name="Narrow panel")).to_be_visible()
            width = rail.bounding_box()["width"]
            self.assertGreater(width, normal_width + 300)
            self.assertAlmostEqual(table.bounding_box()["width"], table_width - (width - normal_width), delta=1)
            expect(preview).to_have_attribute("id", preview_id)
            page.wait_for_function("""() => {
                const image = document.querySelector(".match-receipt-preview img");
                return image.getBoundingClientRect().height >= image.parentElement.clientHeight * 1.99;
            }""")
            self._assert_full_width_detail_rail(page)
            rail.get_by_role("button", name="Narrow panel").click()
            expect(rail.get_by_role("button", name="Widen panel")).to_be_visible()
            self.assertAlmostEqual(table.bounding_box()["width"], table_width, delta=1)

            rail.get_by_role("button", name="Close panel").click()
            expect(rail).not_to_be_in_viewport()
            select_all = page.get_by_role("checkbox", name="Select all matches", exact=True)
            row = page.locator(".match-grid").filter(has_text="Cafe card charge")
            row.get_by_role("checkbox").click()
            expect(select_all).to_have_attribute("aria-checked", "mixed")
            expect(rail).not_to_be_in_viewport()
            select_all.click()
            toolbar = page.get_by_role("group", name="Matching selection")
            expect(toolbar).to_contain_text("2 selected")
            expect(toolbar.get_by_role("button", name="Undo receipt missing")).to_be_visible()
            self.assertLess(toolbar.bounding_box()["y"], table.bounding_box()["y"])
            expect(rail).not_to_be_in_viewport()
            toolbar.get_by_role("button", name="Clear selection").click()
            expect(toolbar).to_be_hidden()

            page.set_viewport_size({"width": 375, "height": 640})
            page.goto("/matching?line=matched")
            rail = self._assert_full_width_detail_rail(page)
            expect(rail.locator(".detail-rail-resize")).to_be_hidden()
            expect(rail.get_by_role("button", name="Widen panel")).to_be_hidden()
            expect(rail.get_by_role("button", name="Close panel")).to_be_in_viewport(ratio=1)
            bounds = rail.bounding_box()
            self.assertGreater(bounds["y"], 0)
            self.assertLessEqual(bounds["y"] + bounds["height"], 640)

    def _assert_report_controls_cover_columns(self, table):
        self.assertTrue(table.locator(".ea-column-head").evaluate("""async columns => {
            const app = document.querySelector(".ea-header");
            const report = document.querySelector(".report-header-bar");
            scrollBy(0, columns.getBoundingClientRect().top - app.getBoundingClientRect().bottom - 4);
            await new Promise(requestAnimationFrame);
            const r = report.getBoundingClientRect();
            const h = columns.getBoundingClientRect();
            const x = Math.min(columns.parentElement.getBoundingClientRect().right, h.right) - 12;
            const y = Math.max(r.top, h.top) + 4;
            return Math.abs(r.top - app.getBoundingClientRect().bottom) < 1
                && y < Math.min(r.bottom, h.bottom)
                && report.contains(document.elementFromPoint(x, y));
        }"""), "The report strip must cover the table headings across the full width while scrolling")

    def test_scrolling_match_columns_do_not_cover_the_report_controls_during_activity(self):
        with self._documents_page(
            count=2, scan_mode="local", include_suggestions=True, extra_transactions=25, hold_matching=True,
        ) as page:
            page.set_viewport_size({"width": 1280, "height": 740})
            page.goto("/matching")
            table = page.get_by_role("region", name="Matches table")
            report = page.locator(".report-header-bar")
            toolbar = page.get_by_role("group", name="Matching selection")
            table.locator(".match-grid").filter(has_text="Travel charge 04").get_by_role("checkbox").click()
            expect(toolbar).to_contain_text("1 selected")
            page.get_by_role("button", name="Run Auto-Match").click()
            page.get_by_role("button", name="Continue with Qwen").click()
            banner = page.get_by_role("region", name="Background activity")
            expect(banner).to_be_visible()

            self._assert_report_controls_cover_columns(table)
            bounds = report.bounding_box()
            self.assertAlmostEqual(toolbar.bounding_box()["y"], bounds["y"] + bounds["height"], delta=1)

            banner.get_by_role("button", name="Cancel", exact=True).click()
            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(banner).to_be_hidden()
            page.wait_for_function("""() => {
                const {bottom} = document.querySelector(".ea-header").getBoundingClientRect();
                const {top} = document.querySelector(".report-header-bar").getBoundingClientRect();
                return Math.abs(top - bottom) < 1;
            }""")

    def test_scrolling_transaction_columns_do_not_peek_out_beside_the_report_controls(self):
        with self._documents_page(count=2, include_suggestions=True, extra_transactions=25) as page:
            page.set_viewport_size({"width": 1280, "height": 740})
            page.goto("/transactions")
            table = page.get_by_role("region", name="Transactions table")
            table.locator(".txn-grid").filter(has_text="Travel charge 04").get_by_role("checkbox").click()
            expect(page.get_by_role("group", name="Transaction selection")).to_contain_text("1 selected")
            self._assert_report_controls_cover_columns(table)

    def test_matching_notice_opens_unavailable_documents_and_removal_persists(self):
        with self._documents_page(count=2, scan_mode="local", missing_originals=True, include_linked=True) as page:
            page.goto("/documents")
            rows = page.locator(".receipt-card")
            page.get_by_role("region", name="Receipts table").get_by_text("Status", exact=True).click()
            expect(rows.first.locator(".receipt-status-badge")).to_have_text("errorUnavailable")
            expect(rows.nth(1).locator(".receipt-status-badge")).to_have_text("errorUnavailable")
            expect(rows.nth(2)).to_contain_text("Cafe 001")

            page.goto("/matching?line=matched")
            expect(page.get_by_text("Previously matched receipt is unavailable")).to_be_visible()
            expect(page.locator(".match-receipt-preview")).to_have_count(0)
            page.get_by_role("button", name="Run Auto-Match").click()
            page.get_by_role("button", name="Continue with Qwen").click()
            page.get_by_role("link", name="Review and remove unavailable receipts").click()

            expect(page).to_have_url(re.compile(r"/documents\?filter=unavailable$"))
            expect(rows).to_have_count(2)
            expect(page.locator(".receipt-unavailable img")).to_have_count(0)
            expect(rows).to_contain_text(["receipt-000.png", "unreviewed.png"])
            page.get_by_role("checkbox", name="Select all receipts").click()
            toolbar = page.get_by_role("group", name="Document selection")
            expect(toolbar.get_by_role("button", name="Rescan selected")).to_be_disabled()
            toolbar.get_by_role("button", name="Remove selected").click()
            dialog = page.get_by_role("dialog", name="Remove Documents")
            expect(dialog.get_by_role("button", name="Remove and delete files")).to_have_count(0)
            dialog.get_by_role("button", name="Remove 2", exact=True).click()
            expect(page.get_by_text("No unavailable receipts", exact=True)).to_be_visible()
            page.reload()
            expect(page.get_by_text("No unavailable receipts", exact=True)).to_be_visible()
            page.get_by_role("link", name="Show all receipts").click()
            expect(rows).to_have_count(1)
            expect(rows.first).to_contain_text("receipt-001.pdf")

    def test_scan_and_match_shows_waiting_then_active_transaction_rows(self):
        with self._documents_page(
            count=2, scan_mode="local", include_linked=True, include_unscanned=True, hold_matching=True,
        ) as page:
            page.goto("/matching")
            page.get_by_role("button", name="Run Auto-Match (1)", exact=True).click()
            count = "Auto-Match will check 1 unmatched transaction for receipt matches."
            expect(page.get_by_text(count, exact=True)).to_be_visible()
            page.get_by_role("button", name="Scan first, then match").click()
            picker = page.get_by_role("dialog", name="Choose a receipt AI provider")
            expect(picker.get_by_text(count, exact=True)).to_be_visible()
            picker.get_by_role("button", name="Continue with Qwen").click()
            table = page.get_by_role("region", name="Matches table")
            waiting = table.get_by_role("img", name="Waiting for receipt scans")
            evaluating = table.get_by_role("img", name="Evaluating match")
            expect(waiting).to_have_count(1)
            expect(evaluating).to_have_count(0)

            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(evaluating).to_have_count(1)
            expect(waiting).to_have_count(0)

            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(page.get_by_role("region", name="Background activity")).to_be_hidden()
            expect(evaluating).to_have_count(0)
            expect(waiting).to_have_count(0)

    def test_matching_row_check_marks_approved_receipts_and_approved_missing_items(self):
        with self._documents_page(count=3, include_linked=True) as page:
            page.goto("/matching")
            table = page.get_by_role("region", name="Matches table")
            row = table.locator(".match-grid").filter(has_text="Cafe 000")
            cell = row.locator(".match-receipt-cell")
            approved = cell.get_by_role("img", name="Approved receipt match", exact=True)
            thumbnail = cell.locator(".receipt-thumbnail img")
            expect(thumbnail).to_have_attribute("src", re.compile(r"&thumbnail=true$"))
            source = thumbnail.get_attribute("src")
            expect(approved).to_be_hidden()
            expect(cell.get_by_role("img", name="Scanned", exact=True)).to_have_count(0)
            missing = table.locator(".match-grid").filter(has_text="Other card charge")
            missing.get_by_text("Other card charge", exact=True).click()
            rail = page.get_by_role("complementary", name="Match details")
            rail.get_by_role("button", name="Receipt Missing", exact=True).click()
            expect(missing.get_by_text("Receipt marked missing", exact=True)).to_be_visible()
            approved_missing = missing.get_by_role("img", name="Approved without receipt", exact=True)
            expect(approved_missing).to_be_hidden()

            table.get_by_role("checkbox", name="Select all matches").click()
            page.get_by_role("button", name="Approve selected", exact=True).click()
            expect(page.get_by_role("button", name="Approved (2)", exact=True)).to_be_visible()
            expect(approved).to_be_visible()
            expect(thumbnail).to_have_attribute("src", source)
            expect(approved_missing).to_be_visible()
            expect(missing.locator(".receipt-thumbnail")).to_have_count(0)
            page.reload()
            expect(approved).to_be_visible()
            expect(approved_missing).to_be_visible()
            row.get_by_role("checkbox").click()
            page.get_by_role("button", name="Unapprove selected", exact=True).click()
            expect(approved).to_be_hidden()
            expect(approved_missing).to_be_visible()

    def test_manual_match_description_is_an_editable_draft_and_duplicate_requires_confirmation(self):
        with self._documents_page(count=3, include_linked=True, scan_mode="local") as page:
            page.goto("/matching")
            page.get_by_text("Other card charge", exact=True).click()
            rail = page.locator(".detail-side-drawer")
            generate = rail.get_by_role("button", name="Generate description", exact=True)
            expect(generate).to_have_count(0)
            rail.get_by_role("button", name="Choose receipt").click()
            picker = page.get_by_role("dialog").filter(has_text="Select a Receipt")
            picker.get_by_text("Cafe 000", exact=True).click()
            expect(page.get_by_text("This receipt is already in use", exact=True)).to_be_visible()
            page.get_by_role("button", name="Cancel", exact=True).click()
            picker.get_by_text("Cafe 002", exact=True).click()
            expect(rail.get_by_text("Manual", exact=True)).to_be_visible()
            generate.click()
            page.get_by_role("button", name="Continue with Qwen", exact=True).click()
            editor = rail.get_by_role("textbox", name="Description", exact=True)
            expect(editor).to_have_value("Coffee and toast at the cafe")
            expect(page.get_by_text("Coffee and toast at the cafe", exact=True)).to_have_count(0)
            editor.fill("Coffee and toast at the airport")
            rail.get_by_role("button", name="Save details", exact=True).click()
            page.reload()
            expect(page.get_by_text("Coffee and toast at the airport", exact=True)).to_be_visible()

    def test_receipt_picker_uses_the_full_window_and_searches_documents(self):
        viewport = {"width": 1100, "height": 680}
        with self._documents_page(
            count=24, include_suggestions=True, include_translations=True, extra_transactions=10,
        ) as page:
            page.set_viewport_size(viewport)
            page.goto("/matching?line=charge-4")
            open_picker = page.get_by_role("button", name="Choose receipt")
            open_picker.click()
            picker = page.get_by_role("dialog", name="Select a Receipt")
            search = picker.get_by_role("textbox", name="Search receipts")
            rows = picker.locator(".receipt-card:visible")
            expect(search).to_be_focused()
            expect(rows).to_have_count(24)
            self.assertGreater(rows.first.bounding_box()["width"], viewport["width"] * 0.9)
            expect(rows.first).to_contain_text("receipt-001.pdf")
            expect(rows.first.get_by_text("Suggested", exact=True)).to_be_visible()
            expect(rows.first.get_by_text("44% Low", exact=True)).to_be_visible()
            expect(rows.first.get_by_text("Similar vendor", exact=True)).to_be_visible()
            expect(rows.first.get_by_role("img", name="Scanned", exact=True)).to_be_visible()
            expect(rows.first.locator(".receipt-thumbnail img")).to_have_attribute("src", re.compile(r"&thumbnail=true$"))

            rows.last.scroll_into_view_if_needed()
            expect(rows.last).to_be_in_viewport(ratio=0.9)
            expect(search).to_be_in_viewport(ratio=1)
            expect(picker.get_by_text("Vendor / File", exact=True)).to_be_in_viewport(ratio=1)

            for query in ("  WEST EXIT BRANCH  ", "東京茶館", "2026-03-20", "receipt-000.png"):
                search.clear()
                expect(rows).to_have_count(24)
                search.fill(query)
                expect(rows).to_have_count(1)
                expect(rows.first).to_contain_text("receipt-000.png")
            rows.first.get_by_role("button", name="Show original").press("Enter")
            expect(rows.first.get_by_text('東京茶館 "本店" <西口>', exact=True)).to_be_visible()
            expect(picker).to_be_visible()

            search.fill("no receipt with this name")
            expect(rows).to_have_count(0)
            expect(picker.get_by_text("No receipts match your search", exact=True)).to_be_visible()
            search.fill("USD 12.50")
            expect(rows).to_have_count(24)
            search.press("Escape")
            expect(picker).to_be_hidden()
            expect(open_picker).to_be_visible()

            page.set_viewport_size({"width": 375, "height": 640})
            open_picker.click()
            expect(search).to_have_value("")
            expect(search).to_be_in_viewport(ratio=1)
            search.fill("receipt-003.png")
            expect(rows).to_have_count(1)
            rows.first.get_by_role("button", name="Assign", exact=True).press("Enter")
            expect(picker).to_be_hidden()

            page.reload()
            row = page.get_by_role("region", name="Matches table").locator(".match-grid").filter(
                has_text="Travel charge 04",
            )
            expect(row.get_by_text("Hotel 003", exact=True)).to_be_visible()
            expect(row.get_by_role("img", name="Approved receipt match", exact=True)).to_be_visible()

    def test_receipt_picker_excludes_unavailable_and_submitted_receipts(self):
        with self._documents_page(count=2, include_linked=True, missing_originals=True) as page:
            page.goto("/matching?line=matched")
            page.get_by_role("button", name="Choose receipt").click()
            picker = page.get_by_role("dialog", name="Select a Receipt")
            expect(picker.get_by_text("No available receipts to assign.", exact=True)).to_be_visible()
            expect(picker.get_by_role("link", name="Open Documents")).to_have_attribute("href", "/documents")
            expect(picker.get_by_role("button", name="Assign", exact=True)).to_have_count(0)

    def test_matching_shows_rich_description_in_table_and_detail(self):
        with self._documents_page(count=3, include_linked=True) as page:
            page.goto("/matching")
            description = "Dinner with 3 entrees and two sides in Munich"
            sort = page.locator(".sortable-header").filter(has_text="Description")
            expect(sort).to_be_in_viewport(ratio=1)
            expect(page.get_by_text(description, exact=True)).to_be_in_viewport(ratio=1)
            sort.click()
            expect(sort).to_have_text("Description \u25b2")
            sort.click()
            expect(sort).to_have_text("Description \u25bc")
            matched = page.get_by_text("Cafe card charge", exact=True)
            other = page.get_by_text("Other card charge", exact=True)
            self.assertLess(matched.bounding_box()["y"], other.bounding_box()["y"])

            search = page.get_by_placeholder("Search matches…")
            search.fill("two sides")
            expect(page.get_by_text("1 of 2 matches")).to_be_visible()
            matched.click()

            rail = page.locator(".detail-side-drawer")
            editor = rail.get_by_role("textbox", name="Description", exact=True)
            expect(editor).to_have_value(description)

            rail.get_by_role("button", name="Close panel").click()
            search.clear()
            other.click()
            expect(rail.get_by_text("Other card charge", exact=True)).to_be_visible()
            expect(editor).to_have_value("")
            save = rail.get_by_role("button", name="Save details", exact=True)
            expect(save).to_be_disabled()
            editor.fill("Airport garage")
            save.click()
            expect(page.get_by_text("Airport garage", exact=True)).to_be_visible()
            expect(editor).to_have_value("Airport garage")
            expect(save).to_be_disabled()

    def test_select_all_and_deselect_keep_receipt_rows_mounted(self):
        with self._documents_page() as page:
            rows = page.locator(".receipt-card")
            checked_rows = rows.locator('[role="checkbox"][aria-checked="true"]')
            select_all = page.get_by_role("checkbox", name="Select all receipts", exact=True)
            toolbar = page.get_by_role("group", name="Document selection")
            drawer = page.locator(".detail-side-drawer")
            expect(rows).to_have_count(_RECEIPT_COUNT)
            row_ids = rows.evaluate_all("(rows) => rows.map(row => row.id)")

            select_all.click()
            expect(checked_rows).to_have_count(_RECEIPT_COUNT)
            expect(toolbar.get_by_role("status")).to_have_text(f"{_RECEIPT_COUNT} selected")
            expect(drawer).not_to_be_in_viewport()
            self.assertTrue(
                rows.evaluate_all("(rows) => rows.map(row => row.id)") == row_ids,
                "Selecting all re-created the receipt rows",
            )

            for width in (1440, 640):
                page.set_viewport_size({"width": width, "height": 1000})
                page.evaluate("window.scrollTo(0, 3000)")
                self.assertGreater(page.evaluate("scrollY"), 1000)
                expect(toolbar).to_be_in_viewport(ratio=1)
                header = page.locator(".ea-header").bounding_box()
                self.assertGreaterEqual(toolbar.bounding_box()["y"] + 1, header["y"] + header["height"])
                for name in ("Rescan selected", "Remove selected", "Clear selection"):
                    expect(toolbar.get_by_role("button", name=name)).to_be_in_viewport(ratio=1)

            toolbar.get_by_role("button", name="Remove selected").click()
            expect(page.get_by_role("dialog")).to_contain_text(f"Remove {_RECEIPT_COUNT} receipts")
            page.get_by_role("button", name="Cancel", exact=True).click()

            select_all.click()
            expect(checked_rows).to_have_count(0)
            expect(toolbar).to_be_hidden()
            self.assertTrue(
                rows.evaluate_all("(rows) => rows.map(row => row.id)") == row_ids,
                "Deselecting all re-created the receipt rows",
            )

            sort = page.locator(".sortable-header").filter(has_text="Vendor / File")
            sort.click()
            expect(sort).to_have_text("Vendor / File \u25b2")
            sort.click()
            expect(rows.first).to_contain_text(f"Hotel {_RECEIPT_COUNT - 1:03d}")
            self.assertEqual(rows.evaluate_all("(rows) => rows.map(row => row.id)"), row_ids[::-1])

    def test_shift_click_on_receipt_contents_extends_selection_and_closes_preview(self):
        with self._documents_page(count=6) as page:
            rows = page.locator(".receipt-card")
            drawer = page.locator(".detail-side-drawer")
            page.get_by_text("Cafe 001", exact=True).click()
            expect(drawer.get_by_label("Vendor", exact=True)).to_have_value("Cafe 001")

            rows.nth(4).locator(".receipt-thumbnail").click(modifiers=["Shift"])
            expect(rows.locator('[role="checkbox"][aria-checked="true"]')).to_have_count(4)
            expect(drawer).not_to_be_in_viewport()
            for index in range(1, 5):
                expect(rows.nth(index).get_by_role("checkbox")).to_be_checked()

            page.get_by_text("Cafe 000", exact=True).click(modifiers=["Shift"])
            expect(rows.first.get_by_role("checkbox")).to_be_checked()
            expect(rows.last.get_by_role("checkbox")).not_to_be_checked()
            expect(page.get_by_role("group", name="Document selection")).to_contain_text("5 selected")

    def test_shift_click_checkboxes_follow_sorted_and_filtered_order(self):
        with self._documents_page(count=7, include_linked=True) as page:
            rows = page.locator(".receipt-card")
            toolbar = page.get_by_role("group", name="Document selection")

            def checkbox(vendor):
                return rows.filter(has=page.get_by_text(vendor, exact=True)).get_by_role("checkbox")

            table = page.get_by_role("region", name="Receipts table")
            table.locator(".sortable-header.receipt-status").click()
            expect(rows.last).to_contain_text("Cafe 001")  # The used receipt moves to the end.
            checkbox("Hotel 006").click()
            checkbox("Hotel 003").click()
            checkbox("Cafe 000").click(modifiers=["Shift"])
            expect(toolbar).to_contain_text("4 selected")
            for vendor in ("Cafe 000", "Cafe 002", "Hotel 003", "Hotel 006"):
                expect(checkbox(vendor)).to_be_checked()
            expect(checkbox("Cafe 001")).not_to_be_checked()

            checkbox("Hotel 006").click(modifiers=["Shift"])
            expect(toolbar).to_contain_text("6 selected")
            expect(checkbox("Hotel 006")).to_be_checked()
            expect(checkbox("Hotel 004")).to_be_checked()
            expect(checkbox("Hotel 005")).to_be_checked()

            toolbar.get_by_role("button", name="Clear selection").click()
            checkbox("Hotel 003").click()
            search = page.get_by_placeholder("Search receipts…")
            search.fill("Cafe")
            expect(rows).to_have_count(3)
            expect(toolbar).to_be_hidden()
            checkbox("Cafe 001").click(modifiers=["Shift"])
            expect(toolbar).to_contain_text("1 selected")
            checkbox("Cafe 000").click(modifiers=["Shift"])
            expect(page.get_by_role("checkbox", name="Select all receipts")).to_be_checked()
            search.clear()
            expect(checkbox("Hotel 003")).not_to_be_checked()

    def test_filtered_selection_stays_in_sync_with_bulk_actions(self):
        with self._documents_page() as page:
            rows = page.locator(".receipt-card")
            checked_rows = rows.locator('[role="checkbox"][aria-checked="true"]')
            select_all = page.get_by_role("checkbox", name="Select all receipts", exact=True)
            toolbar = page.get_by_role("group", name="Document selection")
            page.get_by_placeholder("Search receipts…").fill("Cafe")
            expect(rows).to_have_count(3)

            rows.first.get_by_role("checkbox").click()
            expect(select_all).to_have_attribute("aria-checked", "mixed")
            expect(toolbar).to_contain_text("1 selected")
            expect(page.locator(".detail-side-drawer")).not_to_be_in_viewport()

            select_all.click()
            expect(checked_rows).to_have_count(3)
            expect(toolbar).to_contain_text("3 selected")
            toolbar.get_by_role("button", name="Clear selection").click()
            expect(checked_rows).to_have_count(0)
            expect(select_all).to_have_attribute("aria-checked", "false")

            select_all.click()
            toolbar.get_by_role("button", name="Rescan selected").click()
            consent = page.get_by_role("dialog", name="Choose a receipt AI provider")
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
            expect(warning).to_contain_text("including those hidden by search. This cannot be undone.")
            expect(warning).to_contain_text("Receipt files, transaction matches, and report assignments will be kept.")
            warning.get_by_role("button", name="Cancel", exact=True).click()
            expect(warning).to_be_hidden()
            expect(rows.first).to_contain_text("Cafe 000")

            clear.click()
            warning.get_by_role("button", name="Clear All Scan Data", exact=True).click()
            expect(rows.first).to_contain_text("Not yet reviewed")
            expect(rows.first.locator(".receipt-taken")).to_have_text("2026-03-20")
            expect(rows.first.get_by_role("img", name="Not scanned", exact=True)).to_be_visible()
            expect(search).to_have_value("receipt-000")
            expect(clear).to_be_hidden()
            expect(page.get_by_role("button", name="Scan Unreviewed (4)", exact=True)).to_be_visible()
            page.reload()
            expect(rows.get_by_text("Not yet reviewed", exact=True)).to_have_count(4)

    def test_switching_back_to_openai_can_rescan_available_reviewed_receipts(self):
        with self._documents_page(count=4, scan_mode="local", missing_originals=True) as page:
            documents_url = page.url
            page.goto("/settings")
            page.get_by_role("button", name="OpenAI", exact=True).click()
            model = page.get_by_label("Model", exact=True)
            model.fill("synthetic-openai-model")
            page.get_by_role("button", name="Save Receipt AI Settings", exact=True).click()
            expect(page.get_by_text("Receipt AI settings saved", exact=True)).to_be_visible()
            page.goto(documents_url + "&terminal=open")

            scan = page.get_by_role("button", name="Scan Unreviewed", exact=True)
            search = page.get_by_placeholder("Search receipts…")
            rows = page.locator(".receipt-card")
            chooser = page.get_by_role("dialog", name="No unreviewed receipts")
            disclosure = page.get_by_role("dialog", name="Choose a receipt AI provider")
            terminal = page.locator("#terminal-content")
            expect(page.get_by_text("2 receipt originals unavailable", exact=True)).to_be_visible()
            search.fill("receipt-000")
            expect(rows).to_have_count(1)
            scan.click()
            expect(page.get_by_text("No receipt originals are available to scan in this view.", exact=False)).to_be_visible()
            expect(chooser).to_be_hidden()
            expect(disclosure).to_be_hidden()

            search.fill("Cafe")
            expect(rows).to_have_count(3)
            scan.click()
            expect(chooser).to_contain_text("2 available reviewed receipts in this view")
            chooser.get_by_role("button", name="Rescan Available Receipts", exact=True).click()
            expect(disclosure).to_contain_text("rescan 2 reviewed receipts using OpenAI")
            expect(terminal).not_to_contain_text("OpenAI test scan")
            expect(rows).to_contain_text(["Cafe 000", "Cafe 001", "Cafe 002"])
            disclosure.get_by_role("button", name="Continue with OpenAI", exact=True).click()
            expect(terminal).to_contain_text("OpenAI test scan with synthetic-openai-model")
            for _ in range(2):
                self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(terminal).to_contain_text("Receipt scan results: 2/2 scanned;")
            expect(terminal).to_contain_text("Receipt Rescan complete")
            search.clear()
            expect(rows.get_by_text("Cafe 000", exact=True)).to_be_visible()
            expect(rows.get_by_text("Hotel 003", exact=True)).to_be_visible()
            expect(rows.get_by_text("Scanned receipt-001", exact=True)).to_be_visible()
            expect(rows.get_by_text("Scanned receipt-002", exact=True)).to_be_visible()

    def test_cancelled_local_rescan_resumes_only_unfinished_receipts(self):
        with self._documents_page(count=3, scan_mode="local", missing_originals=True) as page:
            banner = page.get_by_role("region", name="Background activity")
            rows = page.locator(".receipt-card")
            warning = page.get_by_role("dialog", name="Choose a receipt AI provider")
            resume = page.get_by_role("button", name="Resume Rescan (1)", exact=True)
            advance = "/test/advance-scan"

            page.get_by_role("checkbox", name="Select all receipts").click()
            page.get_by_role("button", name="Rescan selected", exact=True).click()
            warning.get_by_role("button", name="Continue with Qwen").click()
            expect(banner).to_contain_text("0/2 scanned")
            self.assertTrue(page.request.post(advance).ok)
            expect(banner).to_contain_text("1/2 scanned")
            banner.get_by_role("button", name="Cancel", exact=True).click()
            expect(banner).to_contain_text("Stopping Qwen")
            self.assertTrue(page.request.post(advance).ok)
            expect(banner).to_be_hidden()
            expect(resume).to_be_visible()
            expect(rows.locator(".receipt-scan-progress")).to_have_count(0)
            expect(rows.locator(".receipt-status-badge").filter(has_text="Rescan pending")).to_have_count(1)
            expect(rows.get_by_text(re.compile(r"^Scanned receipt-00[12]$"))).to_have_count(1)
            expect(rows.get_by_text(re.compile(r"^Cafe 00[12]$"))).to_have_count(1)

            page.reload()
            expect(resume).to_be_visible()
            page.get_by_role("button", name="Scan Unreviewed", exact=True).click()
            expect(page.get_by_text("Choose Resume Rescan to continue.", exact=False)).to_be_visible()
            resume.click()
            expect(warning).to_contain_text("rescan 1 unfinished receipt")
            warning.get_by_role("button", name="Continue with Qwen").click()
            expect(banner).to_contain_text("0/1 scanned")
            self.assertTrue(page.request.post(advance).ok)
            expect(banner).to_be_hidden()
            expect(resume).to_be_hidden()
            expect(rows.get_by_text(re.compile(r"^Scanned receipt-00[12]$"))).to_have_count(2)
            expect(rows.get_by_text("Cafe 000", exact=True)).to_be_visible()
            page.reload()
            expect(resume).to_be_hidden()

    def test_rescan_marks_only_its_batch_and_updates_rows_before_it_finishes(self):
        with self._documents_page(count=4, scan_mode="openai") as page:
            rows = page.locator(".receipt-card")
            first, second, third, untouched = (rows.filter(has_text=f"receipt-{i:03d}.") for i in range(4))
            untouched_id = untouched.get_attribute("id")
            for row in (first, second, third):
                row.get_by_role("checkbox").click()
            page.get_by_role("button", name="Rescan selected", exact=True).click()
            page.get_by_role("button", name="Continue with OpenAI", exact=True).click()

            banner = page.get_by_role("region", name="Background activity")
            expect(first.get_by_role("img", name="Scanning", exact=True)).to_be_visible()
            expect(second.get_by_role("img", name="Queued", exact=True)).to_be_visible()
            expect(third.get_by_role("img", name="Queued", exact=True)).to_be_visible()
            expect(untouched.locator(".receipt-scan-progress")).to_have_count(0)

            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(banner).to_contain_text("1/3 scanned")
            expect(first).to_contain_text("Scanned receipt-000")
            expect(first).to_contain_text("USD 18.5")
            expect(first).to_contain_text("2026-03-19")
            expect(first.locator(".receipt-scan-progress")).to_have_count(0)
            expect(second.get_by_role("img", name="Scanning", exact=True)).to_be_visible()
            expect(third.get_by_role("img", name="Queued", exact=True)).to_be_visible()
            expect(untouched).to_have_attribute("id", untouched_id)

            for _ in range(2):
                self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(banner).to_be_hidden()
            expect(third).to_contain_text("Scanned receipt-002")
            expect(rows.locator(".receipt-scan-progress")).to_have_count(0)

    def test_clear_selected_scan_data_keeps_other_scans_and_receipts(self):
        with self._documents_page(count=3, include_linked=True) as page:
            rows = page.locator(".receipt-card")
            selected = [rows.filter(has_text=f"receipt-{i:03d}.") for i in (0, 1)]
            other = rows.filter(has_text="receipt-002.")
            for row in selected:
                row.get_by_role("checkbox").click()
            action = page.get_by_role("button", name="Clear selected scan data", exact=True)
            action.click()
            dialog = page.get_by_role("dialog", name="Clear receipt scan data")
            expect(dialog).to_contain_text("2 selected receipts")
            dialog.get_by_role("button", name="Cancel", exact=True).click()
            for row in selected:
                expect(row.get_by_role("img", name="Scanned", exact=True)).to_be_visible()

            action.click()
            dialog.get_by_role("button", name="Clear Selected Scan Data", exact=True).click()
            for row in selected:
                expect(row.get_by_role("img", name="Not scanned", exact=True)).to_be_visible()
            expect(action).to_be_disabled()
            expect(other.get_by_role("img", name="Scanned", exact=True)).to_be_visible()
            expect(rows).to_have_count(3)
            page.reload()
            for row in selected:
                expect(row.get_by_role("img", name="Not scanned", exact=True)).to_be_visible()
            expect(other.get_by_role("img", name="Scanned", exact=True)).to_be_visible()

    def test_removal_prompts_to_keep_or_delete_receipt_files(self):
        with self._documents_page(count=3) as page:
            rows = page.locator(".receipt-card")
            previews = rows.locator("img[data-receipt-preview]")
            expect(previews).to_have_count(3)
            files = []
            for preview in previews.all():
                url = preview.get_attribute("data-receipt-preview")
                files.append(Path(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["path"][0]))

            dialog = page.get_by_role("dialog", name="Remove Documents")
            rows.first.get_by_role("button", name="Remove receipt").click()
            expect(dialog).to_contain_text("Remove 1 receipt")
            dialog.get_by_role("button", name="Cancel").click()
            expect(dialog).to_be_hidden()
            expect(rows).to_have_count(3)
            self.assertTrue(all(path.is_file() for path in files))

            rows.first.locator(".receipt-thumbnail").click(button="right")
            page.locator(".q-menu").get_by_text("Remove", exact=True).click()
            dialog.get_by_role("button", name="Remove and keep files").click()
            expect(rows).to_have_count(2)
            self.assertTrue(files[0].is_file())

            page.get_by_role("checkbox", name="Select all receipts").click()
            page.get_by_role("button", name="Remove selected").click()
            expect(dialog).to_contain_text("Remove 2 receipts")
            dialog.get_by_role("button", name="Remove and delete files").click()
            expect(rows).to_have_count(0)
            self.assertTrue(files[0].is_file())
            self.assertFalse(any(path.exists() for path in files[1:]))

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
            open_terminal = banner.get_by_role("button", name="View activity", exact=True)
            expect(page.locator("#terminal-header .terminal-title")).to_have_text("Activity")
            badge = page.locator("#terminal-badge-text")
            terminal = page.locator("#terminal-content")
            at_start = "Receipt Rescan (0%, 0/2 scanned)"
            scanning = page.get_by_role("region", name="Receipts table").get_by_role("img", name="Scanning", exact=True)
            expect(scanning).to_have_count(1)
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
            banner.get_by_role("button", name="View activity", exact=True).click()
            expect(terminal).to_be_visible()
            self.assertTrue(page.url.startswith(documents_url + "&receipt="))
            expect(drawer.get_by_label("Vendor", exact=True)).to_have_value("Cafe 001")

            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(banner).to_be_hidden()
            expect(terminal).to_contain_text("Receipt Rescan complete")
            expect(drawer.get_by_label("Vendor", exact=True)).to_have_value("Scanned receipt-001")

    def test_terminal_results_open_the_receipt_preview_during_and_after_a_scan(self):
        with self._documents_page(count=2, scan_mode="openai") as page:
            page.get_by_role("button", name="Clear Scan Data", exact=True).click()
            page.get_by_role("button", name="Clear All Scan Data", exact=True).click()
            page.get_by_role("button", name="Scan Unreviewed (2)", exact=True).click()
            page.get_by_role("button", name="Continue with OpenAI", exact=True).click()

            banner = page.get_by_role("region", name="Background activity")
            terminal = page.locator("#terminal-content")
            preview = page.locator(".detail-side-drawer img")
            banner.get_by_role("button", name="View activity", exact=True).click()
            page.get_by_placeholder("Search receipts…").fill("receipt-001.pdf")
            expect(page.locator(".receipt-card")).to_have_count(1)

            self.assertTrue(page.request.post("/test/advance-scan").ok)
            live_result = terminal.get_by_role("link", name=re.compile(r"^Scanned receipt-000\.png:"))
            expect(live_result).to_be_visible()
            live_result.click()
            expect(terminal).to_be_visible()
            expect(banner).to_contain_text("1/2 scanned")
            expect(page.locator(".receipt-card.receipt-selected")).to_contain_text("receipt-000.png")
            expect(preview).to_be_in_viewport()
            expect(preview).to_have_attribute("src", re.compile(r"/api/image\?path=.*receipt-000\.png$"))
            expect(preview).to_have_js_property("naturalWidth", 2400)

            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(terminal).to_contain_text("Receipt Analysis complete")
            page.goto("/history?terminal=open")
            expect(terminal).to_be_visible()
            expect(terminal.get_by_role("link")).to_have_count(2)
            expect(terminal.get_by_text("Receipt Analysis complete", exact=True)).to_be_visible()
            warning = terminal.get_by_role("link", name=re.compile(r"^REVIEW REQUIRED: Scanned receipt-001\.pdf:"))
            warning.press("Enter")
            expect(page.locator(".receipt-card.receipt-selected")).to_contain_text("receipt-001.pdf")
            expect(preview).to_be_in_viewport()
            expect(preview).to_have_attribute("src", re.compile(r"/api/pdf-thumb\?path=.*receipt-001\.pdf$"))
            expect(preview).to_have_js_property("naturalWidth", 1200)
            expect(terminal).to_be_visible()

            footer = page.locator(".activity-footer")
            footer.get_by_role("separator", name="Resize activity panel").press("Home")
            terminal.evaluate("element => { element.scrollTop = 0; }")
            latest = footer.get_by_role("button", name="Latest updates")
            expect(latest).to_be_visible()
            latest.press("Enter")
            expect(latest).to_be_hidden()
            self.assertTrue(terminal.evaluate(
                "el => Math.abs(el.scrollHeight - el.clientHeight - el.scrollTop) <= 1"
            ))

            page.evaluate("""Object.defineProperty(navigator, "clipboard", {
                configurable: true,
                value: {writeText: async text => { window.copiedActivity = text; }},
            })""")
            footer.get_by_role("button", name="Copy log").press("Enter")
            expect(page.get_by_text("Copied to clipboard.", exact=True)).to_be_visible()
            self.assertIn("SUCCESS  Receipt Analysis complete", page.evaluate("window.copiedActivity"))
            page.evaluate("""() => {
                navigator.clipboard.writeText = () => Promise.reject(new Error("Denied"));
            }""")
            footer.get_by_role("button", name="Copy log").press("Enter")
            expect(page.get_by_text("Clipboard unavailable.", exact=False)).to_be_visible()
            footer.get_by_role("button", name="Clear view").press("Enter")
            expect(terminal.get_by_text("No updates to show")).to_be_visible()
            expect(terminal.get_by_role("link")).to_have_count(0)
            page.goto("/history?terminal=open")
            expect(terminal.get_by_role("link")).to_have_count(2)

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
            warning = page.get_by_role("dialog", name="Choose a receipt AI provider")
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
            banner.get_by_role("button", name="View activity").click()
            expect(page).to_have_url(documents_url)
            expect(terminal).to_be_visible()
            expect(terminal).to_contain_text("Total: 18.50 USD")

            self.assertTrue(page.request.post("/test/advance-scan").ok)
            expect(banner).to_be_hidden()
            expect(terminal.get_by_role(
                "link", name="Scanned receipt-000.png: Merchant: Scanned receipt-000; "
                "Purchase date: 2026-03-19; Total: 18.50 USD",
                exact=True,
            )).to_be_visible()
            expect(terminal.locator(".terminal-warning").get_by_role("link")).to_have_text(
                "REVIEW REQUIRED: Scanned receipt-001.pdf: Merchant: Scanned receipt-001; "
                "Total: 18.50 USD; Not found: purchase date"
            )
            expect(terminal).to_contain_text(
                "Receipt scan results: 2/2 scanned; 1 with all key fields; 1 requiring review."
            )
            expect(terminal).to_contain_text("Receipt Rescan complete")
