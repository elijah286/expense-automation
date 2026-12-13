"""Receipt dates with overlapping roles, multi-column text and missing evidence."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image

import local_receipts as local
from matching.pipeline import match_transactions_to_receipts
from matching.receipt_dates import lodging_bill_date
from web.service import _receipt_scan_outcome


ACCOUNT = """Guest folio
Arrival: 2025-04-11
Departure: 2025-04-13
Invoice
Company name 2025/04/13
Date Description Charges Credits
2025-04-11 Room charge 150.00
2025-04-12 Room charge 150.00
Total 300.00
Balance 300.00"""


def verify(text, literal="2025/04/13"):
    data = local._merge_pages([dict(vendor="Harbour Hotel", receipt_date=literal, currency="EUR", total_amount=300)])
    data["source_file"] = "receipt.pdf"
    return local._with_printed_facts(Path("receipt.pdf"), data, text, lambda _: None)


class ReceiptDateRoleTests(unittest.TestCase):
    def test_repeated_invoice_day_survives_departure_filter_at_review_confidence(self):
        for literal in ("2025/04/13", "2025-04-13", None):
            with self.subTest(literal=literal):
                result = verify(ACCOUNT, literal)
                self.assertEqual(result["receipt_date"], "2025-04-13")
                self.assertEqual(result["date_basis"], "hotel_bill")
                message, review = _receipt_scan_outcome(result)
                self.assertTrue(review)
                self.assertIn("checkout", message)
                self.assertNotIn("Not found: purchase date", message)
                txn = dict(line_id="1", amount=300, currency="EUR",
                           transaction_date="2025-04-13", merchant_name="Harbour Hotel")
                row, = match_transactions_to_receipts([txn], [result])
                self.assertEqual(row["receipt_id"], "receipt.pdf")
                self.assertLess(row["confidence"], .85)

    def test_confirmed_payment_outranks_invoice_and_conflicts_are_not_repaired(self):
        result = verify(ACCOUNT + "\nPayment date: 2025-04-14")
        self.assertEqual(result["receipt_date"], "2025-04-14")
        self.assertEqual(result["date_source"], "original")
        self.assertNotIn("date_basis", result)
        for extra in ("Payment date: 2025-04-12\nPayment date: 2025-04-14",
                      "Check closed: 2025-04-12\nCheck closed: 2025-04-14",
                      "Departure: 2025-04-15", "Invoice date: 2025-04-10"):
            with self.subTest(extra=extra):
                self.assertFalse(verify(ACCOUNT + "\n" + extra)["receipt_date"])

    def test_checkout_suggestion_requires_itemized_lodging_evidence(self):
        for text in (
            "Departure: 2025-04-13",
            "Invoice\nArrival: 2025-04-11\nDeparture: 2025-04-13\nTotal 300.00",
            "Flight itinerary\n" + ACCOUNT,
            "Reservation confirmation\n" + ACCOUNT,
            "Not yet confirmed\nEstimated total 300.00\n" + ACCOUNT,
            ACCOUNT.replace("2025-04-13", "03/04/25").replace("2025/04/13", "03/04/25"),
        ):
            with self.subTest(text=text):
                self.assertIsNone(lodging_bill_date(text))
        checkout = verify(ACCOUNT.replace("Company name 2025/04/13", ""))
        self.assertEqual(checkout["date_basis"], "hotel_checkout")
        self.assertIn("suggested", _receipt_scan_outcome(checkout)[0])

    def test_foreign_and_localized_dates_must_agree(self):
        text = "Hotel\nFecha de salida 17-05-25\nFecha 17 de mayo de 2025\nCargos 100.00\nSaldo 0.00"
        self.assertEqual(lodging_bill_date(text), ("2025-05-17", "hotel_bill"))
        self.assertIsNone(lodging_bill_date(text.replace("17 de mayo", "18 de mayo")))
        self.assertEqual(lodging_bill_date("房号 123\n退房: 2025年8月13日\n借方 200.00\n合计 200.00"),
                         ("2025-08-13", "hotel_checkout"))

    def test_misaligned_stay_column_can_be_reread_without_a_provider(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "scan.jpg"
            Image.new("RGB", (2600, 3200), "white").save(path)
            text = "Stay details\nArrival Date 28/06/2025\nDeparture Date 0504\nCharges 48.00\nBalance 0.00"
            data = dict(receipt_date="2025-06-27", printed_date="27/06/2025", total_amount=48)
            with (
                patch.object(local, "supports_purchase_date_recovery", return_value=True),
                patch.object(local, "_recognize_photo", side_effect=[
                    "Departure Date 0504", "Arrival Date 27/06/2025\nDeparture Date 28/06/2025",
                ]),
                patch.object(local, "photo_taken_date", return_value="2025-06-30"),
            ):
                local._with_printed_facts(path, data, text, self.fail, date_reader=Mock(side_effect=AssertionError()))
            self.assertEqual(data["receipt_date"], "2025-06-28")
            self.assertEqual(data["date_basis"], "hotel_checkout")

    def test_saved_scan_recovery_fills_both_fields_and_leaves_photo_metadata_separate(self):
        old = dict(receipt_date=None, transaction_date=None, printed_date="2025/04/13", photo_taken_date="2025-04-17")
        with patch.object(local, "read_receipt_text", return_value=ACCOUNT):
            new = local.recover_printed_match_fields(Path("old.pdf"), old, needs_date=True, needs_total=False)
        self.assertEqual(new["receipt_date"], "2025-04-13")
        self.assertEqual(new["transaction_date"], new["receipt_date"])
        self.assertEqual(new["date_source"], "transcription_unverified")
        self.assertNotIn("photo_taken_date", new)
        self.assertIsNone(old["receipt_date"])

    def test_overnight_parking_accepts_only_corroborated_later_payment(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ticket.jpg"
            Image.new("RGB", (800, 1200), "white").save(path)
            for entry, payment, expected in (
                ("2025-06-05", "2025-06-09", "2025-06-09"),
                ("2025-06-05", "2025-06-08", ""),
                ("2025-06-11", "2025-06-09", ""),
            ):
                result = dict(receipt_date="", total_amount=25, vendor="Airport Parking")
                with patch.object(local, "photo_taken_date", return_value="2025-06-09"):
                    local._with_printed_facts(
                        path, result, "Exit\nTotal 25.00", lambda _: None,
                        date_reader=Mock(return_value=(entry, payment)),
                    )
                self.assertEqual(result["receipt_date"], expected)
                if expected:
                    self.assertEqual(result["date_source"], "transcription_unverified")

    def test_parking_reread_uses_payment_and_preserves_camera_only_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ticket.jpg"
            Image.new("RGB", (800, 1200), "white").save(path)
            for payment, expected in (("21 May 25 20:15", "2025-05-21"), (None, "")):
                result = dict(receipt_date="", printed_date=None, total_amount=25, vendor="Airport Parking")
                reader = Mock(return_value=("05/21/2025 8:15 PM", payment))
                with patch.object(local, "photo_taken_date", return_value="2025-05-21"):
                    local._with_printed_facts(path, result, "Exit\nTotal 25.00", lambda _: None, date_reader=reader)
                views, prompt = reader.call_args.args
                self.assertEqual(len(views), 2)
                self.assertIn("parking", prompt)
                self.assertNotIn("2025-05-21", prompt)
                self.assertEqual(result["receipt_date"], expected)
                if not expected:
                    self.assertEqual(result["photo_taken_date"], "2025-05-21")
