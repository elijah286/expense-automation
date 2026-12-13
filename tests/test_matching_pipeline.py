import unittest

from matching.payments import normalize_card_payments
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

    def test_one_charge_picks_one_original_independent_of_file_order(self):
        options = [self.receipt, {**self.receipt, "receipt_id": "receipt-2"}]
        for options_in_order in (options, list(reversed(options))):
            result, = match_transactions_to_receipts([self.transaction], options_in_order)
            self.assertEqual(result["receipt_id"], "receipt-1")
            self.assertEqual(result["confidence"], 1.0)
            self.assertEqual(result["confidence_level"], "high")

    def test_small_score_lead_beats_file_order_without_removing_review_flags(self):
        # A billing variant with an inferred currency scores 82 vs 84 with a stated currency.
        line = {**self.transaction, "merchant_name": "TST *River Cafe Midtown"}
        weaker = {**self.receipt, "receipt_id": "a", "currency_inferred": True}
        stronger = {**self.receipt, "receipt_id": "z"}
        for options in ([weaker, stronger], [stronger, weaker]):
            result, = match_transactions_to_receipts([line], options)
            self.assertEqual(result["receipt_id"], "z")
            self.assertEqual(result["confidence"], 0.84)
            self.assertEqual(result["confidence_level"], "medium")

    def test_tied_transactions_stay_unlinked_even_with_multiple_photos(self):
        lines = [self.transaction, {**self.transaction, "line_id": "line-2"}]
        for options in ([self.receipt], [self.receipt, {**self.receipt, "receipt_id": "receipt-2"}]):
            self.assertTrue(all(not row["receipt_id"] for row in match_transactions_to_receipts(lines, options)))

    def test_only_distinct_settled_payments_can_share_the_same_receipt(self):
        lines = [
            {**self.transaction, "line_id": str(i), "amount": amount}
            for i, amount in enumerate(("15.00", "3.50", "18.50", "15.02"))
        ]
        fare = {"amount": 15, "currency": "USD", "label": "Fare charged"}
        tip = {"amount": 3.5, "currency": "USD", "label": "Tip charged"}
        for second in (tip, {**tip, "label": "Tip"}, {**tip, "currency": "EUR"}, {**tip, "amount": 4}):
            with self.subTest(second=second):
                scanned = {**self.receipt, "card_payments": [fare, second]}
                normalize_card_payments(scanned)
                result = match_transactions_to_receipts(lines, [scanned])
                linked = [row for row in result if row["receipt_id"]]
                if second == tip:
                    self.assertEqual([row["transaction_id"] for row in linked], ["0", "1"])
                    self.assertEqual({row["receipt_payment"] for row in linked}, {"USD:15", "USD:3.5"})
                else:
                    self.assertEqual(linked, [])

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

    def test_billing_name_variant_requires_exact_charge_and_stays_out_of_high_confidence(self):
        line = {**self.transaction, "merchant_name": "TST *River Cafe Midtown"}
        result, = match_transactions_to_receipts([line], [self.receipt])
        self.assertEqual(result["receipt_id"], "receipt-1")
        self.assertEqual(result["confidence_level"], "medium")
        weak, = match_transactions_to_receipts([line], [{**self.receipt, "total_amount": "18.70"}])
        self.assertIsNone(weak["receipt_id"])
        self.assertEqual(weak["review_receipts"], ["receipt-1"])
        generic, = match_transactions_to_receipts(
            [{**line, "merchant_name": "Airport Parking Terminal"}],
            [{**self.receipt, "vendor": "Airport Parking"}],
        )
        self.assertIsNone(generic["receipt_id"])

    def test_processor_descriptor_without_asterisk_matches_only_a_corroborated_vendor(self):
        for processor in ("SQ", "TST"):
            with self.subTest(processor=processor):
                line = {**self.transaction, "merchant_name": f"{processor} RIVER CAFE #123"}
                matched, = match_transactions_to_receipts([line], [self.receipt])
                self.assertEqual(matched["receipt_id"], "receipt-1")
                self.assertEqual(matched["confidence_level"], "medium")
                wrong_charge, = match_transactions_to_receipts([line], [{**self.receipt, "total_amount": 18.70}])
                self.assertIsNone(wrong_charge["receipt_id"])
                other_vendor, = match_transactions_to_receipts([line], [{**self.receipt, "vendor": "Oak Cafe"}])
                self.assertIsNone(other_vendor["receipt_id"])

    def test_refund_amount_cannot_link_a_positive_charge(self):
        result, = match_transactions_to_receipts(
            [{**self.transaction, "amount": "(18.50) USD", "currency": ""}], [self.receipt],
        )
        self.assertIsNone(result["receipt_id"])
        self.assertEqual(result["review_receipts"], [])

    def test_rmb_and_cny_are_the_same_currency_for_stated_charges(self):
        line = {**self.transaction, "amount": "18.50 CNY", "currency": ""}
        receipt = {**self.receipt, "currency": "RMB"}
        matched, = match_transactions_to_receipts([line], [receipt])
        self.assertEqual(matched["receipt_id"], self.receipt["receipt_id"])

        rejected, = match_transactions_to_receipts(
            [{**line, "amount": "18.50 USD"}], [receipt],
        )
        self.assertIsNone(rejected["receipt_id"])
        self.assertEqual(rejected["review_receipts"], ["receipt-1"])

    def test_exact_amount_on_nearby_date_can_be_reviewed_but_not_linked_to_unrelated_merchant(self):
        plausible = {**self.receipt, "vendor": "Oak Pharmacy"}
        dated = {**plausible, "receipt_id": "stale", "receipt_date": "2025-03-10"}
        result, = match_transactions_to_receipts([self.transaction], [dated, plausible])
        self.assertIsNone(result["receipt_id"])
        self.assertEqual(result["review_receipts"], ["receipt-1"])

    def test_single_amount_only_candidate_with_missing_date_is_review_only(self):
        unknown = {**self.receipt, "receipt_date": "", "vendor": ""}
        one, = match_transactions_to_receipts([self.transaction], [unknown])
        self.assertIsNone(one["receipt_id"])
        self.assertEqual(one["review_receipts"], ["receipt-1"])
        two, = match_transactions_to_receipts(
            [self.transaction], [unknown, {**unknown, "receipt_id": "other"}],
        )
        self.assertIsNone(two["receipt_id"])
        self.assertEqual(two["review_receipts"], [])

    def test_archive_only_teaches_explicit_nonconflicting_approvals(self):
        line = {**self.transaction, "merchant_name": "Different Billing Name"}
        path = "/archive/original.pdf"
        report = {
            "expenses": [{
                "kind": "credit_card", "merchant": line["merchant_name"], "approval": {"source_file": path},
            }],
            "receipts": [{"source_file": path, "analysis": self.receipt}],
        }
        aliases = approved_merchant_aliases([], [], {}, history=[report])
        result, = match_transactions_to_receipts([line], [self.receipt], merchant_aliases=aliases)
        self.assertIsNone(result["receipt_id"])
        report["expenses"][0]["approval"]["approved"] = True
        aliases = approved_merchant_aliases([], [], {}, history=[report])
        result, = match_transactions_to_receipts([line], [self.receipt], merchant_aliases=aliases)
        self.assertEqual(result["receipt_id"], "receipt-1")

        current = {**self.receipt, "source_file": "/sample/other.pdf", "vendor": "Oak Pharmacy"}
        aliases = approved_merchant_aliases(
            [line], [current], {"line-1": {"source_file": current["source_file"], "approved": True}}, history=[report],
        )
        result, = match_transactions_to_receipts([line], [self.receipt], merchant_aliases=aliases)
        self.assertIsNone(result["receipt_id"])
