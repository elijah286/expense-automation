"""Offline regression tests for the fields used by the matcher."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pymupdf

from local_receipts import _merge_pages, _with_printed_facts, analyze_receipts_locally
from matching.payments import normalize_card_payments, separate_card_payments
from matching.pipeline import match_transactions_to_receipts
from matching.structured_receipts import structured_receipt

_TABLE = """September 1, 2025
Total $24.30
Delivery fee $19.30
Tip $5.00
Payments
Card ****4321
$19.30
2025-09-02 07:04
Card ****4321
$5.00
2025-09-02 07:09
Delivery locations
Origin
Portland, OR 97201, US
Destination
Salem, OR 97301, US
Service provided by Firvale."""

_LEDGER = """Supplier: Red Leaf Workshop
Starting: 1,200
Ending: 1,310
Total: 110
Equipment hire 2 Days at EUR 8.00 / Day
EUR 16.00
Handling (10.00%)
EUR 1.60
Total EUR 17.60
Amount charged on 14 February 2025 to
Credit card (9582)
(EUR 17.60)
Balance due EUR 0.00"""

_LINK = "https://records.firvale.example/receipt"
_LINE = dict(line_id="one", merchant_name="Firvale", currency="USD", transaction_date="2025-09-02", amount="24.30")


def order(text=_TABLE, link=_LINK):
    return structured_receipt(text, links=(link,))


def sample_pdf(file, text, link):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((36, 42), text)
        page.insert_link(dict(kind=pymupdf.LINK_URI, uri=link,
                              **{"from": pymupdf.Rect(15, 21, 85, 32)}))
        doc.save(file)


class SettlementTests(TestCase):
    def test_two_pdf_exports_have_identical_matching_facts_and_one_link(self):
        with TemporaryDirectory() as temp, patch("socket.socket.connect", side_effect=AssertionError), patch(
            "local_receipts.local_reader", side_effect=AssertionError("No image scan expected")
        ):
            root = Path(temp)
            paths = [str(root / name) for name in ("b.pdf", "a.pdf")]
            for i, path in enumerate(paths):
                sample_pdf(path, _TABLE, _LINK + f"?record={i}")
            self.assertNotEqual(Path(paths[0]).read_bytes(), Path(paths[1]).read_bytes())
            scans = analyze_receipts_locally(paths, root, on_status=lambda _: None, cancel_check=lambda: False)
            self.assertEqual(len(scans), 2)
            first, second = scans
            self.assertEqual({**first, "source_file": ""}, {**second, "source_file": ""})
            self.assertEqual((first["vendor"], first["currency"], first["receipt_date"], first["total_amount"]),
                             ("Firvale", "USD", "2025-09-02", 24.30))
            self.assertTrue(first["currency_inferred"])
            self.assertEqual(first["currency_basis"], "service_locations")
            self.assertEqual(len(separate_card_payments(first)), 2)
            for private in ("4321", "97201", "firvale.example", "Salem"):
                self.assertNotIn(private, json.dumps(first))
            for originals in (scans, scans[::-1]):
                result, = match_transactions_to_receipts([_LINE], originals)
                self.assertEqual(result["receipt_id"], paths[1])
                self.assertEqual(result["confidence_level"], "medium")
            parts = [dict(_LINE, line_id=str(n), amount=n) for n in (5, 19.3)]
            result = match_transactions_to_receipts([_LINE, *parts], [first])
            self.assertIsNone(result[0]["receipt_id"])
            self.assertEqual({row["receipt_payment"] for row in result[1:]}, {"USD:5", "USD:19.3"})

    def test_other_names_and_products_use_the_same_payment_validation(self):
        for seller, service in (("Millgate", "Parcel postage"), ("Estuary", "Excursion"), ("Sunfield", "Installation")):
            with self.subTest(seller=seller):
                text = _TABLE.replace("Firvale", seller).replace("Delivery fee", service)
                text = text.replace("Delivery locations", "Service details")
                result = order(text, f"https://{seller.lower()}.example/statement")
                self.assertEqual(result["vendor"], seller)
                self.assertEqual(result["purchased_items"][0]["description"], service)
                self.assertEqual(result["matched_amount"], 24.30)

    def test_reference_dates_locations_and_amounts_must_agree(self):
        for text in (
            _TABLE.replace("4321", "9911", 1), _TABLE.replace("2025-09-02", "2025-09-05", 1),
            _TABLE.replace("2025-09-02 07:04", "unreadable"), _TABLE.replace("$5.00", "$6.00", 1),
            _TABLE.replace("$19.30", "EUR 19.30", 1), _TABLE.replace("24.30", "24.29"),
            _TABLE.replace("Payments", "Possible charges"), _TABLE.replace("4321", "n/a", 1),
            _TABLE.replace("2025-09-02 07:04", "2025-09-02 07:04\nCard ****1111"),
            _TABLE.replace("US", "AU", 1), _TABLE.replace("97301, US", "97301"),
            _TABLE.replace("Origin", "Customer address"), _TABLE.replace("Salem", "Bill to: Salem"),
            _TABLE.replace("Service provided by", "Payment processed by"),
            _TABLE + "\nPayment date: 2025-08-19", _TABLE + "\nConverted to CAD",
        ):
            with self.subTest(text=text):
                self.assertIsNone(order(text))

    def test_a_link_alone_cannot_name_a_merchant(self):
        for url in ("", "file:///firvale.example", "https://firvale.example.other.invalid/",
                    "https://other.example/?seller=firvale", "https://[invalid"):
            self.assertIsNone(order(link=url))
        self.assertIsNone(order(_TABLE.replace("Service provided by Firvale.", "")))
        self.assertIsNone(order(_TABLE + "\nSeller: A\nSeller: B"))

    def test_explicit_currency_does_not_require_location_or_link(self):
        text = "Seller: Linnet\n" + _TABLE.split("Delivery locations")[0].replace("$", "CAD ")
        receipt = structured_receipt(text)
        self.assertEqual(receipt["currency"], "CAD")
        self.assertNotIn("currency_inferred", receipt)
        self.assertEqual(receipt["vendor"], "Linnet")
        self.assertNotIn("vendor_from_header", receipt)

    def test_explicit_billing_code_takes_priority_over_location(self):
        result = order("Billing currency: CAD\n" + _TABLE)
        self.assertEqual(result["currency"], "CAD")
        self.assertNotIn("currency_inferred", result)
        self.assertIsNone(order("Currency: EUR\n" + _TABLE))
        self.assertIsNone(order("Currency: USD\nCurrency: CAD\n" + _TABLE))

    def test_paid_statement_charge_does_not_use_the_period_start_or_zero_balance(self):
        receipt = structured_receipt(_LEDGER)
        self.assertEqual((receipt["receipt_date"], receipt["total_amount"]), ("2025-02-14", 17.6))
        self.assertEqual(receipt["purchased_items"][0]["description"], "Equipment hire")
        self.assertNotIn("9582", json.dumps(receipt))
        for changed in (
            _LEDGER.replace("1,310", "1,309"), _LEDGER.replace("0.00", "2.00"),
            _LEDGER.replace("(EUR 17.60)", "(EUR 17.50)"), _LEDGER.replace("Amount charged", "Estimated"),
            _LEDGER.replace("Balance due EUR 0.00", ""), _LEDGER.replace("Total: 110", "Total: EUR 110"),
        ):
            self.assertIsNone(structured_receipt(changed))


class CurrencyEvidenceTests(TestCase):
    def test_symbol_on_payment_agrees_with_explicit_or_inferred_iso_total(self):
        for unit, symbol in (("USD", "$"), ("MXN", "$"), ("EUR", "€"), ("GBP", "£"), ("JPY", "¥")):
            scan = dict(total_amount=23, currency=unit, card_payments=[
                {"amount": 23, "label": "Amount paid", "currency": symbol},
            ])
            normalize_card_payments(scan)
            self.assertFalse(scan.get("card_charge_conflict"))
            self.assertFalse(scan["card_payments"])
        scan = _merge_pages([dict(total_amount=23, currency="$", card_payments=[
            {"amount": 23, "label": "Fare charged", "currency": "$"},
        ])])
        row = _with_printed_facts(Path("example.pdf"), scan, "Country: Canada\nTotal $23.00", self.fail)
        self.assertEqual(row["currency"], "CAD")
        self.assertTrue(row["currency_inferred"])
        self.assertFalse(row.get("card_charge_conflict"))

    def test_unresolved_symbol_stays_unknown_and_conflicting_units_stay_blocked(self):
        scan = dict(currency="", currency_symbol="$", total_amount=7, card_payments=[
            dict(amount=7, currency="$", label="Payment"),
        ])
        normalize_card_payments(scan)
        self.assertFalse(scan.get("card_charge_conflict"))
        self.assertFalse(scan["currency"])
        for amount, unit in ((7, "€"), (7, "CAD"), (6, "$")):
            receipt = dict(currency="USD", total_amount=7, card_payments=[
                dict(amount=amount, currency=unit, label="Payment"),
            ])
            normalize_card_payments(receipt)
            self.assertTrue(receipt["card_charge_conflict"])

    def test_an_explicit_foreign_charge_remains_in_its_own_currency(self):
        receipt = dict(currency="CAD", total_amount=26, card_charged_amount=18, card_charged_currency="USD",
                       explicit_card_charge=True, card_payments=[dict(amount=18, currency="$", label="Card payment")])
        normalize_card_payments(receipt)
        self.assertFalse(receipt.get("card_charge_conflict"))
        self.assertEqual(receipt["card_charged_currency"], "USD")
        self.assertEqual(receipt["currency"], "CAD")
