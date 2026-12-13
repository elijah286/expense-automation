import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nicegui import Client, core, ui
from PIL import ExifTags, Image
from starlette.requests import Request

from expense_lines_cache import (
    save_analyses_snapshot,
    save_expense_lines_cache,
    save_pending_deletions,
    save_receipt_line_matches,
    save_submitted_receipts,
)
from persistence.atomic_json import atomic_write_json
from web.service import ExpenseService

with (
    patch("keychain_credentials.warm_up"),
    patch("web.env_paths.user_data_dir", return_value=Path("/nonexistent/documents-ui-test")),
):
    from web import app as documents


class DocumentsSummaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data_dir = Path(temp.name)
        self.service = ExpenseService(self.data_dir)
        for patcher in (
            patch.object(documents, "svc", self.service),
            patch.object(documents, "page_frame"),
            patch.object(core, "loop", asyncio.get_running_loop()),
            patch.object(ui, "timer"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        hotel = str(self.data_dir / "hotel.png")
        cafe = str(self.data_dir / "cafe.png")
        duplicate = str(self.data_dir / "duplicate.png")
        used_only = str(self.data_dir / "used.png")
        for path in (hotel, cafe, duplicate, used_only, self.data_dir / "unmatched.png"):
            Path(path).touch()
        save_analyses_snapshot(self.data_dir, [
            {"source_file": hotel, "vendor": "Tokyo Hotel", "currency": "JPY", "total_amount": 100000},
            {"source_file": cafe, "vendor": "Local Cafe", "currency": "USD", "total_amount": 19.99},
            {"source_file": duplicate, "currency": "JPY", "total_amount": 100000},
            {"source_file": used_only, "currency": "EUR", "total_amount": 10},
            {"source_file": str(self.data_dir / "unmatched.png"), "currency": "USD", "total_amount": 999},
        ])
        self.lines = [
            {"line_id": "hotel", "amount": "USD 1,000.30", "currency": "USD"},
            {"line_id": "refund", "amount": "($0.20)", "currency": "USD"},
            {"line_id": "cafe", "amount": "20.25", "currency": "USD"},
            {"line_id": "used", "amount": "2.50", "currency": "USD"},
            {"line_id": "unlinked", "amount": "405.27", "currency": "USD"},
        ]
        save_expense_lines_cache(self.data_dir, self.lines)
        save_receipt_line_matches(self.data_dir, {
            "hotel": {"best_receipt": hotel, "confidence": .99},
            "refund": {"best_receipt": hotel, "confidence": .99},
            "cafe": {"best_receipt": cafe, "confidence": .99},
        })
        save_submitted_receipts(self.data_dir, {
            duplicate: {"line_id": "hotel"},
            used_only: {"line_id": "used"},
        })

    async def render(self, report=""):
        self.client = Client(ui.page("/documents-test"), request=None)
        self.addCleanup(self.client.delete)
        with self.client:
            await documents.page_documents(Request({"type": "http", "query_string": f"report={report}".encode()}))

    def labels(self):
        return {e.text for e in self.client.elements.values() if isinstance(e, ui.label)}

    def search(self, query):
        search = next(e for e in self.client.elements.values() if isinstance(e, ui.input))
        listener = next(e for e in search._event_listeners.values()
                        if e.handler.__name__ == "_on_search")
        with self.client:
            search._handle_event({"listener_id": listener.id, "args": query})

    async def test_total_uses_each_linked_usd_transaction_once(self):
        await self.render()
        self.assertIn("· USD transaction total: $1,022.85", self.labels())
        self.assertFalse(any("Extracted totals:" in text for text in self.labels()))
        self.search("unmatched.png")
        self.assertIn("· USD transaction total: $0.00", self.labels())

    def test_photo_taken_day_is_labeled_without_setting_the_purchase_date(self):
        path = self.data_dir / "airport.jpg"
        exif = Image.Exif()
        exif[ExifTags.Base.DateTimeOriginal] = "2026:03:20 09:30:00"
        Image.new("RGB", (20, 30), "white").save(path, exif=exif)
        save_analyses_snapshot(self.data_dir, [{"source_file": str(path), "receipt_date": None}])
        receipt, = self.service.get_receipts()
        self.assertEqual(receipt.date, "")
        cells = documents._receipt_cells_html(receipt, scan_state="scanning")
        self.assertRegex(cells, r'<div\b[^>]*\btitle="Photo capture date"[^>]*>2026-03-20</div>')
        self.assertIn('aria-label="Scanning"', cells)

    def test_saved_screenshot_dates_are_visible_and_manual_corrections_survive(self):
        path = self.data_dir / "Screenshot 2025-08-10 at 9.10.05 AM.png"
        Image.new("RGB", (50, 50), "white").save(path)
        save_analyses_snapshot(self.data_dir, [{
            "source_file": str(path), "total_amount": 30, "currency_symbol": "$",
            "vendor": "Ride", "printed_date": "Jul 23 \x00\x0012:15 PM", "purchase_facts": ["Canceled"],
        }])
        receipt, = self.service.get_receipts()
        cells = documents._receipt_cells_html(receipt, scan_state=None)
        self.assertIn("2025-07-23", cells)
        self.assertIn("Year estimated", cells)
        self.assertIn("Canceled", cells)
        scans, _ = self.service._matching_receipt_inputs(lambda _: False)
        self.assertEqual(scans[0]["receipt_date"], receipt.date)
        self.assertTrue(scans[0]["transaction_canceled"])
        for day in ("2024-07-23", ""):
            self.assertTrue(self.service.update_receipt_fields(str(path), {"receipt_date": day}))
            receipt, = self.service.get_receipts()
            self.assertEqual(receipt.display_date, day)
            self.assertNotIn("Year estimated", documents._receipt_cells_html(receipt, scan_state=None))

    def test_receipt_without_confirmed_currency_shows_the_scanned_symbol(self):
        path = str(self.data_dir / "store.jpg")
        save_analyses_snapshot(self.data_dir, [{
            "source_file": path, "total_amount": 18.50, "currency_symbol": "$",
        }])
        receipt, = self.service.get_receipts()
        cells = documents._receipt_cells_html(receipt, scan_state=None)
        self.assertIn("$18.5", cells)
        self.assertNotIn("USD", cells)

    async def test_report_context_does_not_limit_documents_or_linked_transaction_total(self):
        travel = self.service.create_expense_report_group("Travel")
        meals = self.service.create_expense_report_group("Meals")
        empty = self.service.create_expense_report_group("Empty")
        self.service.assign_transactions_to_report(["hotel", "unlinked"], travel.id)
        self.service.assign_transactions_to_report(["cafe"], meals.id)
        self.service.assign_receipts_to_report([str(self.data_dir / "duplicate.png")], meals.id)

        for report in (empty.id, travel.id, "__uncategorized__"):
            with self.subTest(report=report):
                await self.render(report)
                rows = "\n".join(e.content for e in self.client.elements.values()
                                 if isinstance(e, ui.html) and "receipt-cells" in e.classes)
                for name in ("hotel.png", "cafe.png", "duplicate.png", "used.png", "unmatched.png"):
                    self.assertIn(name, rows)
                self.assertIn("5 receipts", self.labels())
                self.assertIn("· USD transaction total: $1,022.85", self.labels())
                self.search("hotel")
                self.assertIn("1 of 5 receipts", self.labels())
                self.assertIn("· USD transaction total: $1,000.10", self.labels())

    async def test_manually_linked_receipt_counts_before_it_is_scanned(self):
        path = self.data_dir / "manual.png"
        path.touch()
        atomic_write_json(self.data_dir / "state.json", {"receipt_paths": [str(path)]})
        self.service.set_manual_match("unlinked", str(path))
        await self.render()
        self.search("manual.png")
        self.assertIn("· USD transaction total: $405.27", self.labels())

    async def test_discloses_when_linked_transactions_lack_usd_amounts(self):
        self.lines[1].update(amount="1500", currency="JPY")
        self.lines[2].update(amount="NaN")
        self.lines[3].update(amount="10", currency="")
        save_expense_lines_cache(self.data_dir, self.lines)
        await self.render()
        self.assertIn("· USD transaction total: $1,000.30 (3 without USD amounts)", self.labels())

    async def test_documents_identifies_missing_originals_without_counting_archives_or_deletions(self):
        missing = self.data_dir / "reimport-me.png"
        archived = self.data_dir / "archived.png"
        pending = self.data_dir / "pending.png"
        available = self.data_dir / "available.png"
        archived.write_bytes(b"synthetic archive receipt")
        available.touch()
        self.service.history.create({
            "submitted_at": "2026-03-19",
            "receipts": [{"source_file": str(archived)}],
        })
        archived.unlink()
        save_pending_deletions(self.data_dir, {"old-report": {"receipt_files": [str(pending)]}})
        atomic_write_json(self.data_dir / "state.json", {
            "receipt_paths": [str(path) for path in (missing, archived, pending, available)],
        })

        report = self.service.create_expense_report_group("Travel")
        await self.render(report.id)

        self.assertIn("1 receipt original unavailable", self.labels())
        rows = "\n".join(e.content for e in self.client.elements.values()
                         if isinstance(e, ui.html) and "receipt-cells" in e.classes)
        self.assertIn(missing.name, rows)
        self.assertNotIn(archived.name, rows)
        self.assertNotIn(pending.name, rows)

    def test_clearing_scans_preserves_files_and_links_after_reopening(self):
        names = ("hotel.png", "cafe.png", "duplicate.png", "used.png", "unmatched.png", "unscanned.png")
        paths = {name: str(self.data_dir / name) for name in names}
        for path in paths.values():
            Path(path).write_bytes(b"synthetic receipt contents")
        state_path = self.data_dir / "state.json"
        report = self.service.create_expense_report_group("Travel")
        atomic_write_json(state_path, {
            "receipt_paths": [paths["cafe.png"], paths["unscanned.png"]],
            "analyses": [{"source_file": paths["cafe.png"], "vendor": "Legacy Cafe"}],
            "receipt_report_assignments": {paths["cafe.png"]: report.id},
        })

        self.assertTrue(self.service.clear_receipt_analyses())

        reopened = ExpenseService(self.data_dir)
        receipts = {r.filename: r for r in reopened.get_receipts()}
        self.assertEqual(receipts.keys(), paths.keys())
        self.assertTrue(all(not r.analyzed and not r.raw_analysis and not r.vendor and not r.total
                            for r in receipts.values()))
        self.assertEqual(receipts["hotel.png"].matched_line_ids, ["hotel", "refund"])
        self.assertEqual(receipts["used.png"].used_by_line_ids, ["used"])
        self.assertEqual(reopened.get_receipt_report_assignments(), {paths["cafe.png"]: report.id})
        for path in paths.values():
            self.assertEqual(Path(path).read_bytes(), b"synthetic receipt contents")
        self.assertNotIn("analyses", json.loads(state_path.read_text(encoding="utf-8")))
        self.assertFalse(reopened.clear_receipt_analyses())

    def test_clearing_scans_leaves_analyses_intact_if_receipt_state_cannot_be_read(self):
        (self.data_dir / "state.json").write_text("{", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            self.service.clear_receipt_analyses()
        self.assertIn("Tokyo Hotel", {r.vendor for r in self.service.get_receipts()})

    def test_clearing_selected_scans_preserves_other_receipt_data_and_resume_work(self):
        hotel = self.data_dir / "hotel.png"
        cafe = self.data_dir / "cafe.png"
        for path in (hotel, cafe):
            path.touch()
        report = self.service.create_expense_report_group("Travel")
        atomic_write_json(self.data_dir / "state.json", {
            "receipt_report_assignments": {str(hotel): report.id},
            "pending_receipt_rescans": [str(hotel), str(cafe)],
        })

        self.assertTrue(self.service.clear_receipt_analyses([str(hotel)]))
        self.assertFalse(self.service.clear_receipt_analyses([str(hotel)]))

        reopened = ExpenseService(self.data_dir)
        receipts = {r.filename: r for r in reopened.get_receipts()}
        self.assertTrue(hotel.is_file())
        self.assertFalse(receipts["hotel.png"].analyzed)
        self.assertFalse(receipts["hotel.png"].rescan_pending)
        self.assertEqual(receipts["hotel.png"].matched_line_ids, ["hotel", "refund"])
        self.assertEqual(reopened.get_receipt_report_assignments(), {str(hotel): report.id})
        self.assertEqual(receipts["cafe.png"].vendor, "Local Cafe")
        self.assertTrue(receipts["cafe.png"].rescan_pending)
