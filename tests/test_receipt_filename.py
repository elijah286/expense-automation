"""Filename clues must agree with real settlement evidence and keep their provenance."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from expense_lines_cache import (
    load_analyses_snapshot, load_approved_matches, save_analyses_snapshot, save_expense_lines_cache,
)
from local_receipts import _with_printed_facts
from matching.pipeline import match_transactions_to_receipts, receipt_match_evidence
from receipt_ai import ReceiptAIConfig
from receipt_matching import _shortlist
from web.service import ExpenseService, purchase_date_review_message

LINE = dict(line_id="spring", merchant_name="CLOUDBERRY 3XEXTRASPACE",
            transaction_date="04-Apr-2025", amount="15.24 USD")
SCAN = dict(source_file="2025-04-04_Cloudberry-ExtraSpace_15.24.png",
            vendor="Extra Space", printed_date="42 days ago", date_source="ambiguous",
            receipt_date="", currency="", currency_symbol="$", total_amount=15.24)


class ReceiptFilenameTests(TestCase):
    def test_repeated_charges_use_the_correct_month_in_both_orders(self):
        later = dict(LINE, line_id="later", transaction_date="04-May-2025")
        other = dict(SCAN, source_file="2025-05-04_Cloudberry-ExtraSpace_15.24_2.png",
                     vendor="null", printed_date="12 days ago", currency="USD")
        for docs in ([SCAN, other], [other, SCAN]):
            results = match_transactions_to_receipts([LINE, later], docs)
            self.assertEqual([r["receipt_id"] for r in results], [SCAN["source_file"], other["source_file"]])
            for result in results:
                self.assertEqual(result["confidence_level"], "medium")
                self.assertIn("filename", result["reasoning"])
            for local in (False, True):
                choices = _shortlist(LINE, docs, {}, include_local_checks=local)
                self.assertEqual(choices[0].path, SCAN["source_file"])
                self.assertTrue(choices[0].can_link)
        self.assertFalse(SCAN["currency"])
        self.assertFalse(SCAN["receipt_date"])

    def test_named_file_plus_printed_product_can_explain_a_billing_descriptor(self):
        doc = dict(SCAN, source_file="2025-04-04_Cloudberry.png")
        self.assertTrue(receipt_match_evidence(LINE, doc).filename_reason)
        self.assertFalse(receipt_match_evidence(LINE, dict(doc, vendor="Different Product")).filename_reason)
        self.assertFalse(receipt_match_evidence(LINE, dict(doc, vendor="")).filename_reason)

    def test_relative_reading_never_replaces_conflicting_calendar_dates(self):
        with patch("local_receipts.photo_taken_date", return_value=""):
            row = _with_printed_facts(Path(SCAN["source_file"]), SCAN.copy(),
                                      "Purchase Date: 2025-04-04\nPayment Date: 2025-05-04", lambda _: None)
        self.assertFalse(row.get("filename_date"))
        self.assertFalse(receipt_match_evidence(LINE, row).filename_reason)

    def test_original_beats_hint_even_if_the_card_posts_a_day_later(self):
        line = dict(LINE, merchant_name="TST *Juniper House", currency="EUR", amount="15.24")
        hint = dict(SCAN, source_file=r"C:\receipts\Juniper-House_2025_04_04_15.24.pdf",
                    vendor="", currency="EUR", currency_symbol="")
        verified = dict(source_file="original.pdf", vendor="Juniper House", receipt_date="2025-04-03",
                        currency="EUR", total_amount=15.24)
        self.assertTrue(receipt_match_evidence(line, hint).filename_reason)
        for pair in ([hint, verified], [verified, hint]):
            row, = match_transactions_to_receipts([line], pair)
            self.assertEqual(row["receipt_id"], "original.pdf")
            self.assertNotIn("filename", row["reasoning"])
            self.assertEqual(_shortlist(line, pair, {})[0].path, "original.pdf")
        contradictory = dict(verified, source_file="2025-02-02_Other-Merchant_99.99.pdf")
        self.assertFalse(receipt_match_evidence(line, contradictory).filename_reason)
        self.assertTrue(receipt_match_evidence(line, contradictory).exact_amount)

    def test_selected_rescan_keeps_previous_month_separate(self):
        with TemporaryDirectory() as tmp, patch("local_receipts.read_receipt_text", return_value="42 days ago"):
            root = Path(tmp)
            paths = [root / SCAN["source_file"], root / "2025-05-04_Cloudberry-ExtraSpace_15.24.png"]
            for index, path in enumerate(paths):
                Image.new("RGB", (60, 80), (index, 0, 0)).save(path)
            lines = [LINE, dict(LINE, line_id="later", transaction_date="04-May-2025")]
            scans = [dict(SCAN, source_file=str(path)) for path in paths]
            scans[1].update(vendor="null", currency="USD", currency_symbol="")
            save_analyses_snapshot(root, scans)
            save_expense_lines_cache(root, lines)
            service = ExpenseService(root)
            for key in ("later", "spring"):
                result = service.rescan_lines_for_match([key], ai=ReceiptAIConfig("", ""))
                self.assertEqual(result["deterministic_updated"], 1)
            self.assertEqual([row.matched_receipt for row in service.get_transactions()], list(map(str, paths)))
            self.assertEqual(service.get_receipt_by_path(str(paths[1])).vendor, "Cloudberry ExtraSpace")
            self.assertFalse(load_approved_matches(root))
            # The literal string "null" must not become an approved merchant alias.
            self.assertEqual(service.approve_matches(["later"]), 1)
            result = service.rescan_lines_for_match(["spring"], ai=ReceiptAIConfig("", ""))
            self.assertEqual(result["deterministic_updated"], 1)
            self.assertEqual(set(load_approved_matches(root)), {"later"})
            service.unapprove_matches(["later"])
            self.assertEqual(service.approve_matches(["spring"]), 1)
            result = service.rescan_lines_for_match(["later"], ai=ReceiptAIConfig("", ""))
            self.assertEqual(result["deterministic_updated"], 1)
            self.assertEqual(set(load_approved_matches(root)), {"spring"})

    def test_bad_metadata_and_conflicting_or_missing_evidence_never_establish_a_link(self):
        for change in (
            {"source_file": "2025-05-04_Cloudberry-ExtraSpace_15.24.png"},
            {"source_file": "2025-04-04_Cloudberry-ExtraSpace_15.24/IMG_0123.png"},
            {"source_file": "2025-04-04_Cloudberry-ExtraSpace_2025-05-04.png"},
            {"source_file": "2025-04-31_Cloudberry-ExtraSpace.png"},
            {"source_file": "04-05-2025_Cloudberry-ExtraSpace.pdf"},
            {"source_file": "2025-04-04_Bluebird-ExtraSpace_15.24.png"},
            {"vendor": "Unrelated shop"}, {"date_edited": True}, {"vendor_edited": True},
            {"receipt_date": "2025-05-04"}, {"transaction_date": "2025-05-04"},
            {"printed_date": "04/05/2025"}, {"currency": "CAD"}, {"currency_symbol": "¥"},
            {"currency_symbol": ""}, {"total_amount": None}, {"total_amount": 15.23},
            {"card_payments": [{"amount": 15.24}]}, {"transaction_canceled": True},
            {"card_charge_conflict": True}, {"currency_conflict": True},
            {"vendor_conflict": True}, {"incomplete_pages": True}, {"total_amount_conflict": True},
        ):
            with self.subTest(change=change):
                doc = {**SCAN, **change}
                row, = match_transactions_to_receipts([LINE], [doc])
                self.assertIsNone(row["receipt_id"])
                self.assertFalse(receipt_match_evidence(LINE, doc).filename_reason)
        reserved, = match_transactions_to_receipts([LINE], [SCAN], reservations={SCAN["source_file"]: {""}})
        self.assertIsNone(reserved["receipt_id"])

    def test_scan_and_legacy_display_keep_inferred_values_separate_from_user_edits(self):
        with TemporaryDirectory() as tmp, patch("local_receipts.photo_taken_date", return_value=""):
            root = Path(tmp)
            path = root / SCAN["source_file"]
            Image.new("RGB", (60, 80), "white").save(path)
            doc = dict(SCAN, source_file=str(path))
            result = _with_printed_facts(path, doc.copy(), "Purchase Date\n42 days ago\nTotal $15.24", lambda _: None)
            self.assertEqual(result["filename_date"], "2025-04-04")
            self.assertEqual(result["filename_vendor"], "Cloudberry ExtraSpace")
            self.assertFalse(result["receipt_date"])
            self.assertFalse(result["currency"])
            save_analyses_snapshot(root, [doc])
            save_expense_lines_cache(root, [LINE])
            service = ExpenseService(root)
            preview, = service.get_receipts()
            self.assertEqual((preview.vendor, preview.date), ("Extra Space", "2025-04-04"))
            self.assertIn("filename", purchase_date_review_message(preview.raw_analysis))
            with patch("local_receipts.read_receipt_text", return_value="Purchase Date\n42 days ago"), patch(
                "local_qwen.local_reader", side_effect=AssertionError("No model call expected")
            ):
                counts = service.rescan_lines_for_match(["spring"], ai=ReceiptAIConfig("", "", mode="local"))
            self.assertEqual(counts["deterministic_updated"], 1)
            linked, = service.get_transactions()
            self.assertEqual(linked.matched_receipt, str(path))
            self.assertFalse(linked.approved)
            self.assertFalse(load_approved_matches(root))
            self.assertEqual(load_analyses_snapshot(root), [doc])
            self.assertTrue(service.update_receipt_fields(str(path), {"receipt_date": "2025-03-14"}))
            self.assertEqual(service.get_receipts()[0].date, "2025-03-14")
            self.assertTrue(service.update_receipt_fields(str(path), {"receipt_date": ""}))
            self.assertFalse(service.get_receipts()[0].date)
