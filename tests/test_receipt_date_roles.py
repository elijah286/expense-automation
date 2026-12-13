"""Receipt dates with overlapping roles, multi-column text and missing evidence."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image

import local_receipts as local
from matching.pipeline import match_transactions_to_receipts
from matching.receipt_dates import lodging_bill_date, read_printed_date, suggested_ride_date
from web.service import _receipt_scan_outcome, _saved_date_evidence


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
    def test_ride_header_is_a_suggestion_even_when_the_model_read_the_same_day(self):
        for label, stamp, day in (
            ("Ride info", "2025-11-14, Fri", "2025-11-14"),
            ("Trip details", "2025-11-12, Wednesday", "2025-11-12"),
        ):
            text = f"Transfer company\n{label}\n\n    {stamp}\n11:50 AM"
            self.assertEqual(read_printed_date(stamp), day)
            for literal in (None, stamp, day):
                with self.subTest(label=label, literal=literal):
                    result = verify(text, literal)
                    self.assertEqual(result["receipt_date"], day)
                    self.assertEqual(result["date_basis"], "ride")
                    message, review = _receipt_scan_outcome(result)
                    self.assertTrue(review)
                    self.assertIn(f"Purchase date: {day}", message)
                    self.assertIn("ride date", message)
                    txn = dict(line_id="1", amount=300, currency="EUR",
                               transaction_date=day, merchant_name="Harbour Hotel")
                    row, = match_transactions_to_receipts([txn], [result])
                    self.assertLess(row["confidence"], .85)

    def test_ride_date_cannot_override_payment_or_resolve_conflicts(self):
        ride = "Ride info\n2025-11-14, Fri"
        paid = verify(ride + "\nPayment date: 2025-11-09", None)
        self.assertEqual(paid["receipt_date"], "2025-11-09")
        self.assertNotIn("date_basis", paid)
        for text in (
            "2025-11-14, Fri", "Printed\n2025-11-14, Fri", "Ride info\n2025-11-14, Mon",
            "Ride info\n2025-02-29, Thu", "Ride info\n11/12/25", "Ride info\n2099-01-01",
            ride + "\nRide info\n2025-11-15, Sat", ride + "\nStatus: Canceled",
            ride + "\nPayment date: 2025-11-09\nPayment date: 2025-11-10",
        ):
            with self.subTest(text=text):
                self.assertFalse(suggested_ride_date(text))
                self.assertFalse(verify(text, None)["receipt_date"])

    def test_saved_ride_does_not_override_manual_edits_or_keep_stale_pdf_results(self):
        import pymupdf
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "transfer.pdf"
            original = {"receipt_date": "", "vendor": "Airport coach", "notes": None}
            for day in ("2025-05-01", "2025-05-02"):
                with pymupdf.open() as pdf:
                    pdf.new_page().insert_text((40, 60), f"Ride info\n{day}")
                    pdf.save(path)
                updated = _saved_date_evidence(original, str(path), "")
                self.assertEqual(updated["receipt_date"], day)
                self.assertEqual(updated["date_basis"], "ride")
                self.assertFalse(original["receipt_date"])
            for change in (dict(date_edited=True), dict(receipt_date="2025-05-09"),
                           dict(transaction_canceled=True), dict(incomplete_pages=True)):
                saved = {**original, **change}
                self.assertEqual(_saved_date_evidence(saved, str(path), ""), saved)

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


class ContextualDateTests(unittest.TestCase):
    def test_control_and_bullet_variants_preserve_the_same_day(self):
        for sep in ("\x00\x00", "\x7f", "\x01", "•", "·", "\ufffd", "▪", "—", "+"):
            with self.subTest(sep=sep):
                r = self.scan("Screenshot 2025-08-10.png", f"Jul 23 {sep} 12:15 PM", "Shop\nJul 23 • 12:15 PM")
                self.assertEqual(r.get("receipt_date"), "2025-07-23")
                self.assertTrue(r["printed_date"].isprintable())

    def scan(self, filename, literal, text, capture="", **fields):
        from matching.receipt_dates import read_printed_date
        data = dict(source_file=filename, vendor="Shop", total_amount=18.5, currency="USD",
                    receipt_date=read_printed_date(literal), printed_date=literal)
        data.update(fields)
        with patch.object(local, "photo_taken_date", return_value=capture):
            return local._with_printed_facts(Path(filename), data, text, lambda _: None)

    def test_missing_year_is_distinct_from_missing_purchase_day(self):
        for name, stamp, expected in (
            ("Screenshot 2025-08-09 at 3.52 PM.png", "Jul 23 \x00\x0012:15 PM", "2025-07-23"),
            ("Screenshot 2025-08-09 085402.png", "23 de julio · 12:15", "2025-07-23"),
            ("Screenshot_20250103-122002.png", "Dec 31 • 10:00 PM", "2024-12-31"),
            ("Screenshot 2024-03-03.png", "2月29日", "2024-02-29"),
        ):
            with self.subTest(name=name):
                r = self.scan(name, stamp, "Shop\n" + stamp + "\n$18.50")
                self.assertEqual(r.get("receipt_date"), expected)
                self.assertEqual(r["date_source"], "transcription_unverified")
                self.assertEqual(r["date_basis"], "screenshot_year")
                log, review = _receipt_scan_outcome(r)
                self.assertTrue(review)
                self.assertIn("screenshot filename", log)
                self.assertNotIn("Not found: purchase date", log)

    def test_year_requires_a_nearby_capture_and_agreeing_weekday(self):
        for stamp, capture, expected in (
            ("Tue Dec 31 09:45", "2025-01-05", "2024-12-31"),
            ("Wed Dec 31 09:45", "2025-01-05", ""),
            ("Feb 29", "2025-03-02", ""),
            ("Apr 31", "2025-05-01", ""),
            ("21 Jul", "2025-12-22", ""),
            ("Jul 21", "", ""),
            ("07/26", "2025-07-26", ""),
            ("", "2025-07-26", ""),
        ):
            with self.subTest(stamp=stamp):
                r = self.scan("invoice 2025-07-21.jpg", stamp, "Shop", capture)
                self.assertEqual(r["receipt_date"], expected)
                if expected:
                    self.assertEqual(r["date_basis"], "photo_year")
                elif capture:
                    self.assertEqual(r["photo_taken_date"], capture)

    def test_ocr_can_supply_a_partial_timestamp_and_preserve_it_for_ranking(self):
        from matching.recommendations import rank_suggestions
        row = self.scan("scan.png", None, "Shop\n~  31 Dec + 12:15 PM\nTotal USD 18.50")
        self.assertFalse(row["receipt_date"])
        self.assertEqual(row["date_month_day"], "12-31")
        message, review = _receipt_scan_outcome(row)
        self.assertTrue(review)
        self.assertIn("year unknown", message)
        self.assertNotIn("Not found: purchase date", message)
        line = dict(line_id="a", merchant_name="Shop", transaction_date="2025-01-01", amount="18.50 USD")
        result = dict(decision="no_match")
        rank_suggestions([line], [row], {"a": result}, {}, {})
        self.assertEqual(result["review_receipts"], ["scan.png"])
        self.assertIn("year unknown", result["suggestion_reasons"]["scan.png"])
        self.assertLess(result["suggestion_scores"]["scan.png"], 85)
        self.assertFalse(result.get("best_receipt"))

    def test_only_an_exact_calendar_interpretation_can_use_capture_for_order(self):
        for literal, text, capture, expected in (
            ("12/11/2025 08:13:03", "Fecha: 12/11/2025 08:13:03", "2025-11-12", "2025-11-12"),
            ("12/11/2025", "Purchase date: 12/11/2025", "2025-12-11", "2025-12-11"),
            ("12/11/2025", "Shop", "2025-11-13", ""),
            ("12/11/2025", "Shop", "", ""),
            ("12/11/2025", "Purchase date: 12/11/2025\nPayment date: 11/10/2025", "2025-11-12", ""),
            ("12/11/2025", "Country: GB\nPurchase date: 12/11/2025", "2025-12-11", "2025-11-12"),
            ("12/11/2025", "Purchase date (MM/DD/YYYY): 12/11/2025", "2025-11-12", "2025-12-11"),
        ):
            with self.subTest(text=text, capture=capture):
                r = self.scan("sale.jpg", literal, text, capture)
                self.assertEqual(r["receipt_date"], expected)
                if expected and capture == expected:
                    self.assertEqual(r["date_basis"], "photo_order")
                    self.assertEqual(r["date_source"], "transcription_unverified")
                    self.assertIn("date order", _receipt_scan_outcome(r)[0])

    def test_non_sale_dates_and_conflicting_days_never_use_photo_context(self):
        for literal, text in (
            ("Jul 23 12:15", "Print date: Jul 23 12:15"),
            ("Jul 23 12:15", "Check-in: Jul 23 12:15"),
            ("Jul 23 12:15", "Booking confirmation\nJul 23 12:15"),
            ("Jul 23 12:15", "100% Fri Jul 23 12:15"),
            ("Jul 23 12:15", "Jul 23 12:15\nJul 24 12:15"),
            ("07/08/2025", "Expiry date: 07/08/2025"),
        ):
            with self.subTest(literal=literal, text=text):
                r = self.scan("Screenshot 2025-08-07.png", literal, text, "2025-08-07")
                self.assertFalse(r["receipt_date"])
                self.assertNotIn("date_month_day", r)

    def test_canceled_status_blocks_both_linking_paths_but_keeps_review(self):
        from matching.pipeline import receipt_match_evidence
        from matching.recommendations import rank_suggestions
        from receipt_matching import _Candidate
        txn = dict(line_id="a", merchant_name="Shop", transaction_date="2025-07-23", amount="18.50 USD")
        for text in ("$18.50 • Canceled", "Transaction cancelled", "Status: Cancelado"):
            r = self.scan("Screenshot 2025-08-10.png", "Jul 23", "Jul 23 · 12:15 PM\n" + text)
            self.assertEqual(r["receipt_date"], "2025-07-23")
            self.assertTrue(r["transaction_canceled"])
            self.assertIn("canceled", _receipt_scan_outcome(r)[0])
            row, = match_transactions_to_receipts([txn], [r])
            self.assertIsNone(row["receipt_id"])
            self.assertFalse(_Candidate(r["source_file"], r, receipt_match_evidence(txn, r)).can_link)
            result = dict(decision="no_match")
            rank_suggestions([txn], [r], {"a": result}, {}, {})
            self.assertIn("canceled", result["suggestion_reasons"][r["source_file"]])
            self.assertLess(result["suggestion_scores"][r["source_file"]], 50)
        for status in ("Cancellation fee paid", "Free cancellation", "If canceled within 24 hours"):
            self.assertFalse(self.scan("a.jpg", "2025-07-23", status).get("transaction_canceled"))

    def test_faded_numeric_dates_and_closeup_require_matching_valid_timestamps(self):
        from matching.receipt_dates import read_printed_date
        for literal in ("26 09 2025 07:06:00", "26 09. 2025 - 07:06:00", "2025 09 26", "26.09.2025 • 07:06"):
            self.assertEqual(read_printed_date(literal), "2025-09-26")
        self.assertFalse(read_printed_date("26 00 2025 07:06:00"))
        for other, expected in (("25 09 2025 07 54 18", "2025-09-25"), ("25.00.2025 07:54:18", "2025-09-26"),
                                ("24.09.2025 07:54:18", "2025-09-26")):
            r = dict(receipt_date="2025-09-26", vendor="Merchant", printed_date="26 09 2025 07:06:00",
                     total_amount=None)
            with (patch.object(local, "photo_taken_date", return_value="2025-09-25"),
                  patch.object(local, "_images", return_value=iter([Image.new("RGB", (100, 200))])),
                  patch.object(local, "sharpened_bands", return_value=iter([])),
                  patch.object(local, "payment_stamp_views", return_value=iter([Mock(), Mock()])),
                  patch.object(local, "supports_purchase_date_recovery", return_value=True),
                  patch.object(local, "_recognize_photo", side_effect=["25.09.2025 07:54:18", other])):
                local._with_printed_facts(Path("scan.jpg"), r, "Date and time 26.00.2025 07:54:10",
                                          lambda _: None, date_reader=lambda *_: (None, None))
            self.assertEqual(r["receipt_date"], expected)
            self.assertEqual(r["date_source"], "transcription_unverified")

    def test_closeup_total_requires_same_amount_and_an_explicit_compatible_code(self):
        for second, expected in (("TOTAL\n$ 31.50 CAD", 31.5), ("TOTAL\n$ 31.51 CAD", None),
                                 ("TOTAL\n$ 31.50 USD", None), ("$ 31.50 CAD", None)):
            r = dict(receipt_date="", total_amount=None)
            with (patch.object(local, "supports_purchase_date_recovery", return_value=True),
                  patch.object(local, "_images", return_value=iter([Image.new("RGB", (100, 200))])),
                  patch.object(local, "_recognize_photo", return_value=second)):
                local._with_printed_facts(Path("scan.jpg"), r, "$ 31.50 CAD", lambda _: None)
            self.assertEqual(r.get("total_amount"), expected)
            if expected:
                self.assertEqual(r["currency"], "CAD")
                self.assertTrue(r["total_from_closeup"])
