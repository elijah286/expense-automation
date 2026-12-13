"""Fictional receipts exercise common evidence across unrelated sellers and providers."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pymupdf

from browser_automation import analyze_receipts_with_llm
from classification.service import item_expense_type, vendor_expense_type
from expense_lines_cache import load_approved_matches, save_analyses_snapshot, save_expense_lines_cache
from local_receipts import _merge_pages, _with_printed_facts, analyze_receipts_locally
from matching.pipeline import match_transactions_to_receipts, receipt_match_evidence
from matching.receipt_details import document_details, suggest_receipt_details
from matching.recommendations import review_payment
from matching.structured_receipts import structured_receipt
from receipt_ai import ReceiptAIConfig
from receipt_matching import match_one_expense_line_to_receipts
from web.service import ExpenseService


_DAY = "2025-05-18"
_LINE = dict(merchant_name="MOONLIGH 28172236", amount="54.75", currency="CAD",
             transaction_date=_DAY, line_id="card")
_ORDER = """Sold by: Moonlight
Service date: 2025-06-10
Payment date: 2025-05-18
2 x Toner CAD 40.00
Notebook CAD 10.00
Subtotal CAD 50.00
Tax CAD 4.75
Grand Total CAD 54.75
Card payment CAD 54.75"""
_SPLIT = """Merchant: Moonlight
2 x Digital printing CAD 18.50
Laser engraving CAD 36.25
Total CAD 54.75
May 18, 2025
Payment Amount
CAD 36.25
Card ending in 3534
May 18, 2025
Payment Amount
CAD 18.50
Card ending in 3534"""
_LEDGER = """Supplier: Shoreline Workshop
2025-05-11 Equipment hire EUR 25.00
2025-05-12 Tool insurance EUR 4.50
2025-05-18 Card payment -EUR 29.50
Balance EUR 0.00"""
_NOTICE = """Your payment of GBP 85.50 to Cloudglass was received.
Cloudglass
Payment date: 2025-05-18
450100 Calibrating microscope GBP 85.50"""
_INVOICE = """Facture
Facture émise par Maple Transit pour:
Fictional Operator
Date de facturation: 20 sept. 2025
Date de la
transaction
Description
Qté
TVA
TVA Montant
Montant net
18 sept. 2025
Transport
1
6%
0,89 EUR
14,81 EUR
Total HT
14,81 EUR
Total TVA 6%
0,89 EUR
Montant total à payer
15,70 EUR
Facture établie au nom et pour le compte de Fictional Operator par:
Maple Transit / Service centre"""


def _scan(text=_ORDER, path="test.pdf"):
    return dict(structured_receipt(text), source_file=path)


def _pdf(path, text):
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 40), text)
        doc.save(path)


class DocumentEvidenceTests(TestCase):
    def test_french_invoice_pdf_reads_transaction_date_and_checks_vat_without_model(self):
        with TemporaryDirectory() as tmp, patch("local_receipts.local_reader") as model:
            path = Path(tmp) / "invoice.pdf"
            _pdf(path, _INVOICE)
            receipt, = analyze_receipts_locally([str(path)], path.parent, on_status=lambda _: None,
                                                cancel_check=lambda: False)
            model.assert_not_called()
        self.assertEqual((receipt["vendor"], receipt["receipt_date"]), ("Maple Transit", "2025-09-18"))
        self.assertEqual((receipt["subtotal"], receipt["tax"], receipt["total_amount"]), (14.81, .89, 15.70))
        self.assertEqual(receipt["purchased_items"], [
            {"description": "Transport", "quantity": 1, "line_total": 14.81, "currency": "EUR"},
        ])
        self.assertEqual(receipt["card_payments"], [])
        self.assertNotIn("explicit_card_charge", receipt)
        self.assertNotIn("Fictional Operator", str(receipt))

    def test_multiple_lines_without_vat_and_a_different_issuer(self):
        text = _INVOICE.replace("Maple Transit", "Violet Stationery").replace("Transport", "Pens")
        text = text.replace("6%\n0,89 EUR\n14,81 EUR\nTotal HT", "-\n-\n10,00 EUR\n18 sept. 2025\nPaper\n2\n-\n-\n4,81 EUR\nTotal HT")
        text = text.replace("Total TVA 6%\n0,89 EUR\n", "").replace("15,70 EUR", "14,81 EUR").replace("EUR", "€")
        receipt = structured_receipt(text)
        self.assertEqual(receipt["total_amount"], 14.81)
        self.assertEqual([i["quantity"] for i in receipt["purchased_items"]], [1, 2])
        self.assertNotIn("tax", receipt)
        self.assertIsNone(structured_receipt(text.replace("18 sept.", "19 sept.", 1)))

    def test_unreconciled_or_ambiguous_invoice_defers_to_scanner(self):
        for old, new in (
            ("15,70 EUR", "15,71 EUR"), ("6%", "7%"), ("0,89 EUR", "0,98 EUR"),
            ("0,89 EUR", "0,89 USD"), ("14,81 EUR", "10,00 EUR"), ("Maple Transit", "Different"),
            ("Fictional Operator", "Other"), ("18 sept. 2025", "unknown"), ("Transport", "Facture annulée"),
            ("Date de facturation", "Solde impayé"), ("Transport", "Account 123456"),
        ):
            with self.subTest(new=new):
                self.assertIsNone(structured_receipt(_INVOICE.replace(old, new, 1)))

    def test_change_seller_and_product_independently(self):
        for vendor in ("Violet Fox", "Münster Hof Hotel", "Molino Norte", "銀河文具"):
            for product, category in (("Toner", "Office Supplies"), ("Dinner", "Meals"),
                                      ("Instrument calibration", "Instrument calibration")):
                with self.subTest(vendor=vendor, product=product):
                    receipt = _scan(_ORDER.replace("Moonlight", vendor).replace("Toner", product))
                    self.assertEqual((receipt["vendor"], receipt["receipt_date"]), (vendor, _DAY))
                    self.assertEqual((receipt["total_amount"], receipt["currency"]), (54.75, "CAD"))
                    line = {**_LINE, "merchant_name": vendor}
                    result, = match_transactions_to_receipts([line], [receipt])
                    self.assertEqual(result["receipt_id"], "test.pdf")
                    types = ["Meals", "Office Supplies", "Hotel", "Instrument calibration"]
                    details = document_details(line, receipt, types, True, {vendor.casefold(): "Hotel"})
                    self.assertEqual(details["suggested_expense_type"], category)
                    self.assertIn("2 " + product.lower(), details["rich_description"])
                    self.assertNotIn("Tax", details["rich_description"])
                    self.assertNotIn("rich_description", document_details(line, receipt, types, False))

    def test_native_text_shared_by_both_modes_and_formats(self):
        with TemporaryDirectory() as tmp, patch("local_receipts.local_reader") as local, patch(
            "browser_automation.build_openai_client"
        ) as cloud:
            root = Path(tmp)
            _pdf(root / "a.pdf", _LEDGER)
            html = """<script>Seller: Hidden</script><h1>Vendedor: Nube Clara</h1>
              <div>Fecha de pago: 18/05/2025</div><table>
              <tr><td>Libros</td><td>42,50 EUR</td></tr><tr><td>Total</td><td>42,50 EUR</td></tr></table>"""
            (root / "b.htm").write_text(html, encoding="utf-8")
            paths = [str(root / name) for name in ("a.pdf", "b.htm")]
            saved = []
            rows = analyze_receipts_locally(paths, root, on_status=lambda _: None, cancel_check=lambda: False)
            cloud_rows = analyze_receipts_with_llm(paths, "fixture", "fake", on_each=saved.append)
            self.assertEqual(saved, cloud_rows)
            for result in (rows, cloud_rows):
                self.assertEqual([r["source_file"] for r in result], paths)
                self.assertEqual([r["vendor"] for r in result], ["Shoreline Workshop", "Nube Clara"])
                self.assertEqual([r["total_amount"] for r in result], [29.50, 42.50])
                self.assertTrue(all(r["receipt_date"] == _DAY and r["currency"] == "EUR" for r in result))
                self.assertTrue(all(r["analysis_source"] == "local" for r in result))
            local.assert_not_called()
            cloud.assert_not_called()

    def test_foreign_currencies_cannot_be_assumed_from_buyer_or_filename(self):
        for prefix, code in (("Country: Canada", "CAD"), ("Country: US", "USD"), ("Country: Australia", "AUD")):
            text = _ORDER.replace("CAD ", "$").replace("Service date:", prefix + "\nService date:")
            self.assertEqual(_scan(text)["currency"], code)
        dollar = _ORDER.replace("CAD ", "$")
        for text in (dollar, dollar + "\nBill to:\nCountry: US", dollar.replace("$", "¥")):
            self.assertIsNone(structured_receipt(text))

    def test_payment_notices_require_independent_seller_date_and_amount(self):
        receipt = _scan(_NOTICE)
        self.assertEqual((receipt["vendor"], receipt["total_amount"], receipt["receipt_date"]), ("Cloudglass", 85.5, _DAY))
        self.assertNotIn("450100", json.dumps(receipt))
        for text in (_NOTICE.replace("85.50", "85.10", 1), _NOTICE.replace("Cloudglass", "Other", 1),
                     _NOTICE.replace("Payment date", "Service date"), _NOTICE.replace("GBP", "EUR", 1)):
            self.assertIsNone(structured_receipt(text))

    def test_matching_and_submit_share_the_selected_original_and_item_type(self):
        with TemporaryDirectory() as tmp, patch("browser_automation.build_openai_client") as client:
            root = Path(tmp)
            service = ExpenseService(root)
            service._settings_path().write_text(json.dumps({
                "portal_expense_types": ["Training", "Office Supplies"], "generate_rich_descriptions": True,
            }))
            scans = []
            for name in ("second.pdf", "first.pdf"):
                path = root / name
                _pdf(path, _ORDER)
                scans.append(_scan(path=str(path)))
            save_analyses_snapshot(root, scans)
            save_expense_lines_cache(root, [_LINE])
            group = service.create_expense_report_group("Supplies")
            service.assign_transactions_to_report(["card"], group.id)
            service.rescan_lines_for_match(["card"], ai=ReceiptAIConfig("fixture", "", generate_rich_descriptions=True))
            line, = service.get_transactions()
            self.assertEqual(line.matched_receipt, str(root / "first.pdf"))
            self.assertEqual(line.expense_type, "Office Supplies")
            self.assertIn("2 toner", line.rich_description)
            self.assertTrue(service.get_report_readiness(group.id).ready)
            self.assertFalse(load_approved_matches(root))
            client.assert_not_called()

    def test_payment_can_appear_before_or_after_the_printed_total(self):
        for order in (_ORDER, _ORDER.replace("Card payment", "Amount paid"),
                      _ORDER.replace("Grand Total CAD 54.75\nCard payment CAD 54.75",
                                     "Payment CAD 54.75\nTotal CAD 54.75")):
            with self.subTest(order=order):
                receipt = _scan(order)
                self.assertEqual(receipt["total_amount"], 54.75)
                self.assertFalse(receipt["card_payments"])

    def test_conflicts_must_fall_back_to_configured_scanner(self):
        for text in (
            _ORDER.replace("54.75", "54.70", 1), _ORDER.replace("50.00", "40.00"),
            _ORDER.replace("CAD", "USD", 1), _ORDER.replace("Sold by", "Bill to"),
            _ORDER + "\nMerchant: Other", _ORDER + "\nPaid on: 2025-05-22", _ORDER + "\nTotal CAD 10.00",
            _ORDER + "\nCard payment CAD 9", _ORDER + "\nPayment Amount\nunreadable",
            _ORDER + "\nBalance due CAD 5.00", _ORDER + "\nPayment canceled", _ORDER + "\nRefund",
            _ORDER.replace("Payment date", "Event date"), _ORDER.replace(_DAY, "04/05/2025"),
            _ORDER.replace("CAD 10.00", "CAD 9.99"), _ORDER + "\n" + _ORDER,
            _LEDGER.replace("29.50", "29.49"), _LEDGER.replace("Card payment", "Adjustment"),
            _LEDGER + "\nPayment date: 2025-05-12", _ORDER + "\nPayment: 9.75",
            _LEDGER + "\n2025-05-19 Service EUR 9.50", _LEDGER + "\nTip EUR 1.00",
            _SPLIT.replace("3534", "0000", 1), _SPLIT.replace("May 18", "May 17", 1),
            _SPLIT.replace("Card ending in 3534", "", 1), _SPLIT.replace("CAD 36.25", "CAD 36.26", 1),
        ):
            with self.subTest(text=text):
                self.assertIsNone(structured_receipt(text))

    def test_multi_page_aliases_keep_branch_numbers(self):
        a = {"vendor": "Café Orchid #42, Ltd"}
        self.assertFalse(_merge_pages([a, {"vendor": "CAFE ORCHID 42"}]).get("vendor_conflict"))
        self.assertTrue(_merge_pages([a, {"vendor": "CAFE ORCHID 43"}])["vendor_conflict"])
        scan = _merge_pages([{"currency": "EUR", "total_amount": 14}])
        _with_printed_facts(Path("photo.jpg"), scan, "Fournisseur: Violette\nDate de paiement: 2025-05-18\nTotal 14 EUR", self.fail)
        self.assertEqual(scan["vendor"], "Violette")

    def test_generic_types_reference_history_and_custom_options(self):
        options = ["Training", "Transport", "Tools", "Telescope hire"]
        history = {"river grove 11223344": "Training"}
        self.assertEqual(vendor_expense_type("River Grove #33226644", options, history), "Training")
        self.assertEqual(vendor_expense_type("Bayside Telescope Hire", options, {}), "Telescope hire")
        self.assertFalse(vendor_expense_type("Unknown", options, {}))
        self.assertFalse(vendor_expense_type("Acme Training", ["Training (staff)", "Training (external)"], {}))
        history["river grove 22334455"] = "Tools"
        self.assertFalse(vendor_expense_type("River Grove 33226644", options, history))
        self.assertFalse(item_expense_type([dict(description=x, line_total=20) for x in options], options))
        details = document_details(_LINE, _scan(), ["Other", "Taxi", "Travel"], True)
        self.assertNotIn("suggested_expense_type", details)
        self.assertIn("2 toner", details["rich_description"])

    def test_contradictory_types_are_excluded_from_both_models_and_old_guesses(self):
        for item, inappropriate in (("Plumbing repairs", "Hotel"), ("Toner", "Airfare"), ("Dinner", "Parking")):
            receipt = _scan(_ORDER.replace("Toner", item))
            options = [inappropriate, "Business purchases"]
            old = {"moonlight": inappropriate}
            self.assertNotIn("suggested_expense_type", document_details(_LINE, receipt, options, True, old))
            for mode in ("local", "openai"):
                with self.subTest(item=item, mode=mode), patch("local_receipts.read_receipt_details_locally") as local, patch(
                    "browser_automation.build_openai_client"
                ) as cloud:
                    warnings = []
                    answer = {"expense_type": inappropriate}
                    local.return_value = [answer]
                    api = cloud.return_value.__enter__.return_value.responses.create
                    api.return_value.output_text = json.dumps(answer)
                    result = suggest_receipt_details(
                        _LINE, receipt, options, ReceiptAIConfig("fixture", "fake", mode=mode, generate_rich_descriptions=True),
                        Path("."), cancel_check=lambda: False, on_warning=warnings.append,
                    )
                    schema = (local.call_args.args[3] if mode == "local"
                              else api.call_args.kwargs["text"]["format"]["schema"])
                    self.assertEqual(schema["properties"]["expense_type"]["enum"], ["Business purchases", None])
                    self.assertNotIn("suggested_expense_type", result)
                    self.assertIn(item.lower(), result["rich_description"])
                    self.assertTrue(warnings)

    def test_prior_general_category_survives_when_no_specific_option_fits(self):
        options = ["Miscellaneous Supplies", "Hotel", "Airfare"]
        receipt = _scan(_ORDER.replace("Toner", "Ventilation cleaning"))
        result = document_details(_LINE, receipt, options, True, {"moonlight": "Miscellaneous Supplies"})
        self.assertEqual(result["suggested_expense_type"], "Miscellaneous Supplies")
        self.assertIn("cleaning", result["rich_description"])


class BillingEvidenceTests(TestCase):
    def test_clipped_names_need_distinctive_evidence_and_exact_settlement(self):
        receipt = _scan()
        for merchant in ("MOONLIGH 123456789", "MOONLIGHT 123456"):
            row, = match_transactions_to_receipts([{**_LINE, "merchant_name": merchant}], [receipt])
            self.assertEqual(row["receipt_id"], receipt["source_file"])
        for changes in (dict(merchant_name="MOONLIGH"), dict(merchant_name="MOON 123456789"),
                        dict(merchant_name="MOONLIT 12345678"), dict(currency="USD"),
                        dict(transaction_date="2025-05-25"), dict(amount="54.76")):
            self.assertIsNone(match_transactions_to_receipts([{**_LINE, **changes}], [receipt])[0]["receipt_id"])
        for name in ("Moonlight West", "Moonlighting", "Moonlight East"):
            self.assertFalse(receipt_match_evidence(_LINE, {**receipt, "vendor": name}).merchant_matches)

    def test_omitted_middle_words_and_truncated_final_word_preserve_branches(self):
        for descriptor, vendor, matches in (
            ("Briar Elm North", "Briar Hotel Elm North", True),
            ("Briar Elm South", "Briar Hotel Elm North", False),
            ("PXY Marigold Field Mainten", "Marigold Field Maintenance", True),
            ("PXY Marigold Field Mainten", "Marigold Meadow Maintenance", False),
        ):
            e = receipt_match_evidence({"merchant_name": descriptor}, {"vendor": vendor})
            self.assertEqual(e.merchant_matches, matches)

    def test_different_sellers_do_not_count_as_duplicate_photos(self):
        receipt = _scan()
        other = _scan(_ORDER.replace("Moonlight", "Moonlighs"), "other.pdf")
        preview = {"decision": "review", "suggestion_scores": {"test.pdf": 80, "other.pdf": 79}}
        self.assertIsNone(match_transactions_to_receipts([_LINE], [receipt, other])[0]["receipt_id"])
        self.assertTrue(review_payment(_LINE, receipt, preview, alternatives=(other,))[1])
        with patch("local_qwen.local_reader") as reader:
            reader.return_value.return_value = {"decision": "match", "candidate_scores": {"r1": 90, "r2": 90}}
            result = match_one_expense_line_to_receipts(
                ai=ReceiptAIConfig("", "", mode="local"), line=_LINE, analyses=[receipt, other], app_dir=Path("."),
            )
            self.assertFalse(result["best_receipt"])
            self.assertIn("multiple sellers", result["reason"])
        other["vendor"] = "Moonlight Ltd"
        self.assertEqual(match_transactions_to_receipts([_LINE], [receipt, other])[0]["receipt_id"], "other.pdf")
        self.assertFalse(review_payment(_LINE, receipt, preview, alternatives=(other,))[1])

    def test_unrelated_component_does_not_block_a_reconciled_posting(self):
        receipt = _scan(_SPLIT)
        self.assertNotIn("3534", json.dumps(receipt))
        part = {**_LINE, "amount": "18.50", "line_id": "component"}
        total, other = match_transactions_to_receipts([_LINE, {**part, "merchant_name": "Somewhere Else"}], [receipt])
        self.assertEqual(total["receipt_id"], "test.pdf")
        self.assertFalse(other["receipt_id"])
        total, other = match_transactions_to_receipts([_LINE, part], [receipt])
        self.assertFalse(total["receipt_id"])
        self.assertEqual(other["receipt_payment"], "CAD:18.5")
        details = document_details(part, receipt, ["Digital printing", "Laser engraving"], True)
        self.assertEqual(details["suggested_expense_type"], "Digital printing")
        self.assertNotIn("engraving", details["rich_description"])
