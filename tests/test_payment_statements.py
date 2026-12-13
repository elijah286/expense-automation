"""A paid balance is not an extra transaction or a zero-price purchase."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import pymupdf

from local_receipts import read_structured_receipt, verify_scanned_receipt
from matching.payments import receipt_reservations

_STATEMENT = """Equipment service
Total Charges (CAD)
73.90
Total Payments (CAD)
-73.90
Total Charges (CAD)
0.00
Amount Due ()
0.00"""


def write_pdf(path, text):
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((40, 40), text)
        pdf.save(path)


class PaidStatementTests(TestCase):
    def scan(self, text, **changes):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "paid.pdf"
            write_pdf(path, text)
            row = dict(currency="CAD", receipt_date="2025-01-01", total_amount=0, matched_amount=0)
            return verify_scanned_receipt(path, {**row, **changes}, lambda _: None)

    def test_offsetting_payment_is_independent_of_balance(self):
        for currency in ("CAD", "EUR"):
            with self.subTest(currency=currency):
                result = self.scan(_STATEMENT.replace("CAD", currency), currency=currency)
                self.assertEqual((result["total_amount"], result["matched_amount"]), (73.90, 73.90))
                self.assertTrue(result["printed_total_verified"])

    def test_never_infer_a_settlement_from_partial_or_conflicting_evidence(self):
        for text in (
            _STATEMENT.replace("-73.90", "-73.80"), _STATEMENT.replace("-73.90", "73.90"),
            _STATEMENT.replace("Payments (CAD)", "Payments (GBP)"), _STATEMENT.replace("0.00", "1.00"),
            _STATEMENT.split("Amount Due")[0], _STATEMENT + "\nTotal Charges (CAD) 25.00",
            _STATEMENT + "\nTotal Payments (CAD) -73.90",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.scan(text)["total_amount"], 0)
        self.assertEqual(self.scan(_STATEMENT, total_amount=12)["total_amount"], 12)
        self.assertEqual(self.scan(_STATEMENT, card_charge_conflict=True)["total_amount"], 0)

    def test_same_payment_reserved_across_exports_but_not_another_order(self):
        with TemporaryDirectory() as tmp:
            scans = []
            for i, reference in enumerate(("One", "One", "Two")):
                path = Path(tmp) / f"{i}.pdf"
                write_pdf(path, "Sold by: Woodland Press\nPayment date: 2025-05-18\n"
                          f"Order {reference}\nPosters CAD 48.20\nTotal CAD 48.20")
                scan = read_structured_receipt(path, lambda: False)
                scans.append(dict(scan, source_file=str(i)))
            reserved = receipt_reservations(scans, {"paid": {"source_file": "0"}}, {})
            self.assertEqual(reserved, {"0": {""}, "1": {""}})
