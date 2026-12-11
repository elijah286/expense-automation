import unittest

from matching.pipeline import match_transactions_to_receipts


class MerchantEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.transaction = {
            "line_id": "line-1",
            "merchant_name": "River Cafe",
            "transaction_date": "2026-03-10",
            "amount": "18.50",
            "currency": "USD",
        }
        self.receipt = {
            "receipt_id": "receipt-1",
            "vendor": "River Cafe",
            "receipt_date": "2026-03-10",
            "total_amount": "18.50",
            "currency": "USD",
        }

    def test_exact_amount_does_not_override_conflicting_merchants(self):
        for receipt_date in ("2026-03-10", "2026-01-10"):
            with self.subTest(receipt_date=receipt_date):
                result, = match_transactions_to_receipts(
                    [self.transaction],
                    [{**self.receipt, "vendor": "Oak Pharmacy", "receipt_date": receipt_date}],
                )
                self.assertIsNone(result["receipt_id"])

    def test_shared_store_number_is_not_merchant_evidence(self):
        result, = match_transactions_to_receipts(
            [{**self.transaction, "merchant_name": "River Cafe #123"}],
            [{**self.receipt, "vendor": "Oak Pharmacy #123"}],
        )
        self.assertIsNone(result["receipt_id"])

    def test_missing_merchant_leaves_the_line_for_fallback(self):
        result, = match_transactions_to_receipts(
            [self.transaction], [{**self.receipt, "vendor": ""}],
        )
        self.assertIsNone(result["receipt_id"])

    def test_matching_local_language_name_keeps_the_receipt(self):
        result, = match_transactions_to_receipts(
            [{**self.transaction, "merchant_name": "PAYMENT \u6771\u4eac"}],
            [{**self.receipt, "vendor": "\u6771\u4eac"}],
        )
        self.assertEqual(result["receipt_id"], self.receipt["receipt_id"])
        self.assertEqual(result["confidence_level"], "high")

    def test_same_merchant_and_exact_amount_with_distant_date_stays_for_review(self):
        result, = match_transactions_to_receipts(
            [self.transaction], [{**self.receipt, "receipt_date": "2026-01-10"}],
        )
        self.assertEqual(result["receipt_id"], self.receipt["receipt_id"])
        self.assertEqual(result["confidence_level"], "medium")
        self.assertIn("flagged for review", result["reasoning"])
