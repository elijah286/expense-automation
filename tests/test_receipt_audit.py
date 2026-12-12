"""Regression examples use only synthetic receipts and never call a provider."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from expense_lines_cache import (
    load_analyses_snapshot, load_approved_matches, load_receipt_line_matches,
    save_analyses_snapshot, save_expense_lines_cache, save_receipt_line_matches,
)
from matching.pipeline import match_transactions_to_receipts, receipt_match_evidence, representative_receipt_copy
from matching.receipt_dates import read_printed_date, printed_purchase_date
from receipt_ai import ReceiptAIConfig
from web.service import ExpenseService


LINE = dict(line_id="one", merchant_name="Maple Bistro", amount="18.50 USD", transaction_date="2025-03-19")
SCAN = dict(source_file="a", vendor="Maple Bistro", currency="USD", total_amount=18.5,
            receipt_date="2025-03-19", transaction_date="2025-03-19", card_payments=[])


class ReceiptRegressionTests(unittest.TestCase):
    def test_clock_variants_preserve_civil_day(self):
        for stamp in (
            "19.03.2025 - 08:08:17", "19.03.2025, 08:08:17", "March 19, 2025 at 12:07 p.m.",
            "Wed, March 19, 2025 3:15 PM", "2025-03-19T23:55:30.028-07:00", "2025-03-19 09:00 GMT+01:00",
        ):
            with self.subTest(stamp=stamp):
                self.assertEqual(read_printed_date(stamp), "2025-03-19")
                self.assertEqual(printed_purchase_date("Transaction date: " + stamp, allow_timestamp=False),
                                 "2025-03-19")

    def test_do_not_guess_conflicts(self):
        for stamp in ("Thu, March 19, 2025", "03/04/2025 7:10 p.m.", "29.02.2025 - 14:55"):
            self.assertFalse(read_printed_date(stamp))
        self.assertFalse(printed_purchase_date("Printed: 2025-03-19 7:10 p.m.", allow_timestamp=True))

    def test_international_amounts(self):
        for amount, code, total in (
            ("18,50 EUR", "EUR", 18.50), ("1.234,56 EUR", "EUR", 1234.56),
            ("1,234.56 USD", "USD", 1234.56), ("1\u202f234,56 EUR", "EUR", 1234.56),
            ("1,234 JPY", "JPY", 1234), ("1.234 KWD", "KWD", 1.234),
            ("1,234.567 KWD", "KWD", 1234.567),
        ):
            with self.subTest(amount=amount):
                line = {**LINE, "amount": amount}
                receipt = {**SCAN, "currency": code, "total_amount": total}
                self.assertTrue(receipt_match_evidence(line, receipt).exact_amount)

    def test_refunds_and_conflicts(self):
        for amount in ("−18.50 USD", "18.50- USD", "(18.50) USD", "USD 18.50 EUR", "18.50 / 25.00 USD"):
            self.assertFalse(receipt_match_evidence({**LINE, "amount": amount}, SCAN).exact_amount)
        self.assertFalse(receipt_match_evidence({**LINE, "currency": "EUR"}, SCAN).exact_amount)

    def test_review_only_near_amount_cannot_beat_exact_payment(self):
        near = {**SCAN, "total_amount": 18.51}
        correct = {**SCAN, "receipt_date": "2025-03-18", "transaction_date": "2025-03-18", "source_file": "b"}
        for scans in ([near, correct], [correct, near]):
            match, = match_transactions_to_receipts([LINE], scans)
            self.assertEqual(match["receipt_id"], "b")
        review, = match_transactions_to_receipts([LINE], [near])
        self.assertIsNone(review["receipt_id"])
        self.assertEqual(review["review_receipts"], ["a"])
        self.assertFalse(receipt_match_evidence(LINE, near).exact_amount)

    def test_legacy_scans_do_not_promote_item_prices_or_subtotals(self):
        old = {**SCAN, "total_amount": 26, "subtotal": 18.5, "line_items": [{"amount": 18.5}]}
        del old["card_payments"]
        self.assertFalse(receipt_match_evidence(LINE, old).exact_amount)

    def test_same_photo_with_secondary_differences(self):
        second = {**SCAN, "source_file": "b", "merchant_location": {"venue": "Concourse"},
                  "tip_amount": 2.5, "pre_tip_amount": 16, "line_items": [{"amount": 16}]}
        for scans in ([SCAN, second], [second, SCAN]):
            self.assertIsNotNone(representative_receipt_copy(scans))
        self.assertEqual(representative_receipt_copy([{**SCAN, "currency": ""}, second]), 1)
        for change in ({"currency": "EUR"}, {"receipt_date": "2025-03-20"}, {"total_amount": 18.51},
                       {"vendor": "Hill Bistro"}, {"card_charged_amount": 14, "card_charged_currency": "USD"},
                       {"total_amount_conflict": True}, {"card_payments": [{"amount": 5}]}):
            with self.subTest(change=change):
                self.assertIsNone(representative_receipt_copy([SCAN, {**second, **change}]))


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.service = ExpenseService(self.root)
        self.path = str(self.root / "receipt.gif")
        Path(self.path).touch()
        self.ai = ReceiptAIConfig("test", "")
        self.scan = {**SCAN, "source_file": self.path}
        save_analyses_snapshot(self.root, [self.scan])
        save_expense_lines_cache(self.root, [LINE])
        self.service.run_full_matching_pipeline(ai=self.ai)
        self.assertEqual(load_receipt_line_matches(self.root)["one"]["best_receipt"], self.path)

    def test_clearing_a_date_clears_the_fallback_and_the_suggestion(self):
        self.assertTrue(self.service.update_receipt_fields(self.path, {"receipt_date": ""}))
        row, = load_analyses_snapshot(self.root)
        self.assertFalse(row.get("transaction_date"))
        self.assertFalse(row.get("receipt_date"))
        self.service.run_full_matching_pipeline(ai=self.ai)
        self.assertFalse(load_receipt_line_matches(self.root)["one"]["best_receipt"])

    def test_date_correction_releases_the_original_suggestion(self):
        self.assertFalse(self.service.update_receipt_fields(self.path, {"receipt_date": "09/10/26"}))
        self.assertTrue(self.service.update_receipt_fields(self.path, {"receipt_date": "2025-06-19"}))
        second = {**LINE, "line_id": "two", "transaction_date": "2025-06-19"}
        save_expense_lines_cache(self.root, [LINE, second])
        self.service.run_full_matching_pipeline(ai=self.ai)
        self.assertEqual(self.service.approve_all_high_confidence(), 1)
        self.assertEqual(set(load_approved_matches(self.root)), {"two"})

    def test_successful_rescan_retires_old_suggestion(self):
        def scan(paths, ai, log, *, on_each, **kwargs):
            on_each({**self.scan, "total_amount": 84.25})
        with patch.object(self.service, "_scan_receipt_files", side_effect=scan):
            self.service.rescan_receipts([self.path], ai=ReceiptAIConfig("test", "fake"))
        self.assertFalse(load_receipt_line_matches(self.root))
        self.assertEqual(self.service.approve_all_high_confidence(), 0)

    def test_approved_user_decision_is_protected(self):
        self.service.approve_match("one")
        self.service.update_receipt_fields(self.path, {"vendor": "Maple Bistro Downtown"})
        self.assertEqual(load_receipt_line_matches(self.root)["one"]["best_receipt"], self.path)
        self.assertEqual(load_approved_matches(self.root)["one"]["source_file"], self.path)

    def test_bulk_approval_cannot_consume_one_payment_twice(self):
        row = {"best_receipt": self.path, "confidence": 1, "auto_matched": True}
        save_receipt_line_matches(self.root, {"one": row, "two": row})
        self.assertEqual(self.service.approve_all_high_confidence(), 0)

    def test_bulk_approval_preserves_two_separately_paid_charges(self):
        payments = [{"label": "Fare charged", "amount": 15, "currency": "USD"},
                    {"label": "Tip charged", "amount": 3.5, "currency": "USD"}]
        save_analyses_snapshot(self.root, [{**self.scan, "card_payments": payments}])
        row = {"best_receipt": self.path, "confidence": 1, "auto_matched": True}
        save_receipt_line_matches(self.root, {"one": {**row, "receipt_payment": "USD:15"},
                                              "two": {**row, "receipt_payment": "USD:3.5"}})
        self.assertEqual(self.service.approve_all_high_confidence(), 2)
