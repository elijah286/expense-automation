import unittest

from matching.pipeline import approved_merchant_aliases, match_transactions_to_receipts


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

    def test_same_merchant_and_exact_amount_do_not_override_missing_or_distant_dates(self):
        for day in ("", "2026-01-10"):
            with self.subTest(day=day):
                result, = match_transactions_to_receipts([self.transaction], [{**self.receipt, "receipt_date": day}])
                self.assertIsNone(result["receipt_id"])

    def test_billing_prefix_and_company_suffix_can_match_but_shared_generic_word_cannot(self):
        result, = match_transactions_to_receipts(
            [{**self.transaction, "merchant_name": "TST *RIVER CAFE #123"}],
            [{**self.receipt, "vendor": "River Café LLC"}, {**self.receipt, "vendor": "Oak Cafe", "receipt_id": "other"}],
        )
        self.assertEqual(result["receipt_id"], "receipt-1")

    def test_tied_receipts_and_tied_transactions_stay_unlinked(self):
        options = [self.receipt, {**self.receipt, "receipt_id": "receipt-2"}]
        for options_in_order in (options, list(reversed(options))):
            result, = match_transactions_to_receipts([self.transaction], options_in_order)
            self.assertIsNone(result["receipt_id"])
        lines = [self.transaction, {**self.transaction, "line_id": "line-2"}]
        self.assertTrue(all(not row["receipt_id"] for row in match_transactions_to_receipts(lines, [self.receipt])))

    def test_only_unambiguous_approved_merchant_aliases_are_used(self):
        original = {**self.transaction, "merchant_name": "Billing Alias"}
        new = {**original, "line_id": "line-2"}
        receipt = {**self.receipt, "source_file": "/sample/river.pdf"}
        approved = {"line-1": {"source_file": "/sample/river.pdf", "approved": True}}
        aliases = approved_merchant_aliases([original], [receipt], approved)
        result, = match_transactions_to_receipts([new], [receipt], merchant_aliases=aliases)
        self.assertEqual(result["receipt_id"], "/sample/river.pdf")

        other = {**receipt, "source_file": "/sample/oak.pdf", "vendor": "Oak Cafe"}
        approved["line-2"] = {"source_file": "/sample/oak.pdf", "approved": True}
        aliases = approved_merchant_aliases([original, new], [receipt, other], approved)
        result, = match_transactions_to_receipts([new], [receipt], merchant_aliases=aliases)
        self.assertIsNone(result["receipt_id"])
