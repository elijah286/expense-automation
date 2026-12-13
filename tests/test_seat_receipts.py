import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pymupdf

from expense_lines_cache import (
    load_analyses_snapshot, load_approved_matches, save_analyses_snapshot, save_expense_lines_cache,
)
from local_receipts import analyze_receipts_locally
from matching.payments import separate_card_payments
from matching.pipeline import match_transactions_to_receipts
from matching.receipt_details import suggest_receipt_details
from matching.seat_receipts import southwest_seat_receipt
from receipt_ai import ReceiptAIConfig, receipt_scan_conflicts
from web.service import ExpenseService


_TRIP = "Your seat is confirmed.\nFlight 1: Tuesday, 03/03/2026\nFlight 2: Friday, 03/06/2026\nPayment information"
_COSTS = "Total cost\nAir - ABCDEF\nPreferred seat x1\n$\n30.00\nStandard seat x1\n$\n39.00\nTotal\n$\n69.00"
_PAYMENTS = (
    "Payment\nFebruary 25, 2026\nPayment Amount\n$39.00\nMastercard ending in 1234\n"
    "February 25, 2026\nPayment Amount\n$30.00\nMastercard ending in 1234"
)
_FOOTER = "Seat refunds/exchanges: see terms.\nSouthwest Airlines\n123 Sample Drive\nDallas, TX 75235"
_LINE = {"merchant_name": "SOUTHWES 1234567890123", "line_id": "total", "amount": "69.00 USD",
         "currency": "USD", "transaction_date": "25-Feb-2026"}


def seat_pdf(payments=_PAYMENTS):
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 300), _TRIP)
        page = doc.new_page()
        page.insert_text((50, 60), _COSTS)
        page.insert_text((310, 60), payments)
        page.insert_text((50, 300), _FOOTER)
        return doc.tobytes()


class SeatReceiptTests(TestCase):
    def test_rescan_and_match_searchable_pdf_without_vision_or_cloud(self):
        with TemporaryDirectory() as temp, patch(
            "local_receipts.local_reader", side_effect=AssertionError("Unexpected image scan")
        ), patch("browser_automation.build_openai_client", side_effect=AssertionError("Unexpected cloud call")):
            root = Path(temp)
            svc = ExpenseService(root)
            source = svc.import_uploaded_content("test.pdf", seat_pdf())
            svc._settings_path().write_text(json.dumps({
                "portal_expense_types": ["Meals", "Airfare", "Transportation"], "generate_rich_descriptions": True,
            }))
            save_expense_lines_cache(root, [_LINE])
            group = svc.create_expense_report_group("Sample")
            svc.assign_transactions_to_report(["total"], group.id)
            save_analyses_snapshot(root, [{
                "source_file": source, "vendor_conflict": True, "card_charge_conflict": True,
                "items_incomplete": True, "currency_symbol": "$", "local_retry": "incomplete",
            }])
            ai = ReceiptAIConfig("", "", mode="local", generate_rich_descriptions=True)
            messages = []
            self.assertEqual(svc.rescan_receipts([source], messages.append, ai=ai)["rescanned"], 1)
            row, = load_analyses_snapshot(root)
            self.assertEqual(row["vendor"], "Southwest Airlines")
            self.assertEqual((row["receipt_date"], row["total_amount"], row["currency"]), ("2026-02-25", 69, "USD"))
            self.assertTrue(row["currency_inferred"])
            self.assertEqual([x["line_total"] for x in row["purchased_items"]], [30, 39])
            self.assertEqual([x["amount"] for x in row["card_payments"]], [39, 30])
            self.assertFalse(receipt_scan_conflicts(row))
            self.assertFalse(row.get("items_incomplete"))
            self.assertNotIn("1234", json.dumps(row))
            self.assertNotIn("ABCDEF", json.dumps(row))
            self.assertFalse(any("Retried" in s for s in messages))
            self.assertIn("1 with all key fields", messages[-1])
            result = svc.rescan_lines_for_match(["total"], ai=ai)
            self.assertEqual(result["deterministic_updated"], 1)
            txn, = svc.get_transactions()
            self.assertEqual((txn.matched_receipt, txn.expense_type), (source, "Airfare"))
            self.assertIn("1 preferred seat, 1 standard seat", txn.rich_description)
            self.assertTrue(svc.get_report_readiness(group.id).ready)
            self.assertFalse(load_approved_matches(root))

    def test_never_claim_both_total_and_individual_postings(self):
        receipt = southwest_seat_receipt("\n".join((_TRIP, _COSTS, _PAYMENTS, _FOOTER)))
        receipt["source_file"] = "test.pdf"
        parts = [dict(_LINE, line_id=str(amount), amount=str(amount)) for amount in (39, 30)]
        lines = [_LINE, *parts, dict(_LINE, line_id="other", amount="42.00")]
        result = match_transactions_to_receipts(lines, [receipt])
        self.assertEqual([r["transaction_id"] for r in result if r["receipt_id"]], ["39", "30"])
        self.assertEqual(len(separate_card_payments(receipt)), 2)
        self.assertIsNone(match_transactions_to_receipts(
            [_LINE], [receipt], reservations={"test.pdf": {"USD:39"}},
        )[0]["receipt_id"])
        self.assertIsNone(match_transactions_to_receipts(
            [_LINE], [{**receipt, "same_card_payment_total": False}],
        )[0]["receipt_id"])
        self.assertIsNone(match_transactions_to_receipts(
            [dict(_LINE, merchant_name="Southwestern Market")], [receipt],
        )[0]["receipt_id"])

    def test_require_a_complete_and_consistent_table(self):
        text = "\n".join((_TRIP, _COSTS, _PAYMENTS, _FOOTER))
        for change in (
            text.replace("69.00", "68.00"), text.replace("$30.00", "$31.00"),
            text.replace("39.00", "35.00", 1), text.replace("1234", "5555", 1),
            text.replace("February 25", "February 26", 1), text.replace("Dallas, TX 75235", ""),
            text.replace("Southwest Airlines", "Another airline"), text + "\nPayment canceled",
            text + "\nPayment Amount $35.00", text + "\nConverted to CAD", text + "\n" + text,
        ):
            with self.subTest(change=change):
                self.assertIsNone(southwest_seat_receipt(change))

    def test_single_card_posting_and_split_descriptions(self):
        single = "Payment\nFebruary 25, 2026\nPayment Amount\n$69.00\nVisa ending in 1234"
        row = southwest_seat_receipt("\n".join((_TRIP, _COSTS, single, _FOOTER)))
        self.assertEqual(row["card_payments"], [])
        self.assertEqual(row["total_amount"], 69)
        split = southwest_seat_receipt("\n".join((_TRIP, _COSTS, _PAYMENTS, _FOOTER)))
        for enabled in (False, True):
            ai = ReceiptAIConfig("", "", mode="local", generate_rich_descriptions=enabled)
            details = suggest_receipt_details(
                dict(_LINE, amount="30.00 USD"), split, ["Meals", "Airfare"], ai, Path("."),
                cancel_check=lambda: False, on_warning=self.fail,
            )
            self.assertEqual(details["suggested_expense_type"], "Airfare")
            self.assertEqual("rich_description" in details, enabled)
            if enabled:
                self.assertIn("preferred seat", details["rich_description"])
                self.assertNotIn("standard seat", details["rich_description"])

    def test_unreconciled_table_uses_existing_local_reader(self):
        with TemporaryDirectory() as temp, patch("local_receipts.local_reader") as reader:
            pdf = Path(temp) / "receipt.pdf"
            pdf.write_bytes(seat_pdf(_PAYMENTS.replace("$39.00", "$44.00")))
            reader.return_value.return_value = {"vendor": "Fallback"}
            analyze_receipts_locally([str(pdf)], pdf.parent, on_status=lambda _: None, cancel_check=lambda: False)
            self.assertEqual(reader.return_value.call_count, 2)
