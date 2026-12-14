"""Resolve a single ride across a fare page and a route page using local PDF evidence."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pymupdf

from expense_lines_cache import load_analyses_snapshot, save_analyses_snapshot
from local_receipts import analyze_receipts_locally
from web.service import ExpenseService


def ride_pdf(path, *, brand="rover", product="RoverXL", portal=None, extra=""):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 50), (
            f"Thanks for riding, Alex\nTotal MX$43.25\nTrip fare MX$43.25\nPayments\n"
            f"Card MX$43.25\nInvoice https://t.{brand}.test/invoice\nTrip details\n{product}"
        ))
        page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(40, 45, 117, 60),
                          "uri": f"https://help.{brand}.test/riders"})
        page = pdf.new_page()
        page.insert_text((40, 50), f"You rode with Sam\nTrip type Business\nTrip ID ride-001\n{extra}")
        page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(40, 45, 117, 60),
                          "uri": portal or f"https://riders.{brand}.test/trips"})
        pdf.save(path)


class RideReceiptTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "document.pdf"
        self.scan = {
            "source_file": str(self.path), "vendor": "", "vendor_conflict": True,
            "receipt_date": "2026-03-18", "currency": "MXN", "total_amount": 43.25,
            "notes": "On-device Qwen scan: verify merchant manually.",
        }
        self.service = ExpenseService(self.root)

    def test_conflicting_page_transcriptions_resolve_on_scan(self):
        ride_pdf(self.path)
        fare = {"vendor": "Rover", "receipt_date": "March 18, 2026", "total_amount": 43.25, "currency": "MXN"}
        with patch("local_receipts.local_reader") as reader:
            reader.return_value.side_effect = [fare, {"vendor": "Route Stop"}]
            scan, = analyze_receipts_locally(
                [str(self.path)], self.root, on_status=lambda _: None, cancel_check=lambda: False,
            )
        self.assertEqual(scan["vendor"], "Rover")
        self.assertNotIn("vendor_conflict", scan)
        self.assertNotIn("verify merchant", scan["notes"])

    def test_existing_scan_with_unbranded_ride_class_needs_no_rescan(self):
        ride_pdf(self.path, brand="sunbeam", product="Business Comfort")
        save_analyses_snapshot(self.root, [self.scan])
        with patch("local_receipts.local_reader", side_effect=AssertionError("Unexpected model call")):
            doc, = self.service.get_receipts()
            self.assertEqual(doc.display_vendor, "Sunbeam")
            self.assertNotIn("verify merchant", doc.notes)
            self.assertNotIn("vendor_conflict", doc.raw_analysis)
            self.assertEqual((doc.total, doc.currency, doc.date), ("43.25", "MXN", "2026-03-18"))
            scans, _ = self.service._matching_receipt_inputs(lambda _: False)
            self.assertEqual(scans[0]["vendor"], doc.vendor)
        self.assertEqual(load_analyses_snapshot(self.root), [self.scan])

    def test_respect_saved_choices_and_incomplete_scans(self):
        ride_pdf(self.path)
        for override in ({"vendor_edited": True}, {"vendor": "Manual Taxi", "vendor_edited": True},
                         {"vendor": "Other Taxi"}, {"incomplete_pages": True}):
            with self.subTest(override=override):
                save_analyses_snapshot(self.root, [{**self.scan, **override}])
                doc, = self.service.get_receipts()
                self.assertEqual(doc.vendor, override.get("vendor", ""))

    def test_unrelated_hosts_and_combined_receipts_stay_unresolved(self):
        for i, changes in enumerate((
            {"portal": "https://riders.other.test/trips"},
            {"portal": "https://riders.rover.test.evil.test/trips"},
            {"portal": "https://riders.rover.test@other.test/trips"},
            {"extra": "Merchant: Another Taxi"},
            {"extra": "Total MX$50.00"},
        )):
            with self.subTest(changes=changes):
                path = self.root / f"2026-03-18_Rover_{i}.pdf"
                ride_pdf(path, **changes)
                save_analyses_snapshot(self.root, [{**self.scan, "source_file": str(path)}])
                doc, = self.service.get_receipts()
                self.assertFalse(doc.vendor)
                self.assertTrue(doc.raw_analysis["vendor_conflict"])
