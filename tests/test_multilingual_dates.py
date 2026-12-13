"""Shared date rules for purchases, invoices and payment tables."""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pymupdf
from babel.dates import format_date, format_datetime

import local_receipts
from matching.receipt_dates import lodging_bill_date, printed_purchase_date, read_printed_date
from matching.structured_receipts import structured_receipt
from web.service import _receipt_scan_outcome, _saved_date_evidence


def scan(text, filename="store.pdf", literal=None):
    fields = local_receipts._merge_pages([dict(vendor="Printer", receipt_date=literal, total_amount=18, currency="EUR")])
    fields["source_file"] = filename
    return local_receipts._with_printed_facts(Path(filename), fields, text, lambda _: None)


class MultilingualDateTests(unittest.TestCase):
    def test_purchase_and_payment_headings_with_local_calendar_styles(self):
        headings = {
            "en_US": "Sale date", "en_GB": "Date of receipt", "es_ES": "Fecha de venta",
            "es_MX": "Fecha de transacción", "fr_FR": "Date d’achat", "de_DE": "Belegdatum",
            "it_IT": "Data dello scontrino", "pt_BR": "Data da compra", "pt_PT": "Data do recibo",
            "nl_NL": "Datum van aankoop", "ca_ES": "Data de compra", "pl_PL": "Data paragonu",
            "cs_CZ": "Datum prodeje", "sv_SE": "Kvittodatum", "nb_NO": "Kjøpsdato", "da_DK": "Købsdato",
            "fi_FI": "Ostopäivä", "ru_RU": "Дата чека", "uk_UA": "Дата покупки",
            "ja_JP": "購入日時", "zh_CN": "购买日期", "zh_TW": "交易時間", "ko_KR": "구매 날짜",
            "ar_EG": "تاريخ الشراء", "hi_IN": "खरीद की तिथि", "th_TH": "วันที่ชำระเงิน",
            "tr_TR": "Satın alma tarihi", "el_GR": "Ημερομηνία αγοράς", "he_IL": "תאריך רכישה",
            "id_ID": "Tanggal pembelian", "vi_VN": "Ngày giao dịch", "ms_MY": "Tarikh pembelian",
            "ro_RO": "Data achiziției", "hu_HU": "Vásárlás dátuma", "bn_IN": "ক্রয়ের তারিখ",
            "ta_IN": "வாங்கிய தேதி",
        }
        stamp = datetime(2025, 11, 14, 16, 30)
        for locale, label in headings.items():
            for value in (format_date(stamp, "medium", locale=locale), format_date(stamp, "long", locale=locale),
                          format_date(stamp, "full", locale=locale), format_datetime(stamp, "medium", locale=locale)):
                with self.subTest(locale=locale, value=value):
                    text = f"Locale: {locale}\n{label}:\n{value}"
                    self.assertEqual(printed_purchase_date(text, allow_timestamp=False), "2025-11-14")
                    self.assertEqual(printed_purchase_date(f"{label}: {value}", allow_timestamp=True), "2025-11-14")

    def test_general_scanner_across_media_without_language_metadata(self):
        for filename in ("restaurant.jpg", "parking.png", "supplies.pdf", "subscription.html"):
            for label in (
                "FECHA DE TRANSACCION / Payment date: November 14th, 2025 9:30 AM",
                "Date du reçu | vendredi 14 novembre 2025 à 11h50",
                "تاريخ الشراء: الجمعة، ١٤ نوفمبر ٢٠٢٥", "購入日時：２０２５年１１月１４日（金） １６:００",
                "Datum des Kaufs [TT.MM.JJJJ]: 14.11.2025, 09:30 Uhr",
                "Data da compra\n14 de novembro de 2025 às 10:00",
            ):
                with self.subTest(filename=filename, label=label):
                    result = scan("Invoice date: 2025-11-12\n" + label, filename)
                    self.assertEqual(result["receipt_date"], "2025-11-14")
                    self.assertEqual(result["date_source"], "original")
                    self.assertIn("Purchase date: 2025-11-14", _receipt_scan_outcome(result)[0])

    def test_unlabeled_transcriptions_and_payment_cells(self):
        for value in ("14 ноября 2025 г. в 10:20", "۱۴/۱۱/۲۰۲۵", "2025年11月14日金曜日",
                      "14 tháng 11, 2025", "14 de nov. de 2025", "יום שישי, 14 בנובמבר 2025"):
            with self.subTest(value=value):
                self.assertEqual(read_printed_date(value), "2025-11-14")

    def test_numeric_order_and_competing_roles(self):
        for text in ("Fecha de compra: 03/04/2025", "Дата покупки: 31.02.2025",
                     "Date du reçu: jeudi 14 novembre 2025", "Fälligkeitsdatum: 14.11.2025",
                     "Fecha de reserva: 14/11/2025", "Date de livraison: 14 novembre 2025",
                     "Data de pagamento: 14/11/2025\nDate de vente: 15 novembre 2025",
                     "Fecha de factura: 14/11/2025\nKaufdatum: 03/04/2025",
                     "Date format: MM/DD/YYYY\nKaufdatum (TT.MM.JJJJ): 03.04.2025"):
            with self.subTest(text=text):
                self.assertFalse(scan(text)["receipt_date"])
        for text in ("Fecha de compra (DD/MM/AAAA): 03/04/2025", "Locale: fr_FR\nPayment date: 03/04/2025",
                     "DATA DA COMPRA: 03/04/2025\nFecha de venta: 3 de abril de 2025"):
            self.assertEqual(scan(text)["receipt_date"], "2025-04-03")

    def test_non_sale_dates_cannot_confirm_a_model_guess(self):
        for text in ("Fecha de reserva: 14/11/2025", "Date de livraison: 14 novembre 2025",
                     "Fälligkeitsdatum: 14.11.2025", "有効期限：2025年11月14日",
                     "تاريخ الاستحقاق: ١٤/١١/٢٠٢٥"):
            with self.subTest(text=text):
                self.assertFalse(scan(text, literal="2025-11-14")["receipt_date"])

    def test_parking_hotel_and_register_dates_keep_their_roles(self):
        parking = "Entrada: 12/11/2025 08:30\nSalida: 14 de noviembre de 2025 a las 16:00"
        self.assertEqual(scan(parking, "parking.jpg")["receipt_date"], "2025-11-14")
        self.assertEqual(scan("Check closed: 14 ноября 2025 г. в 10:20", "meal.jpg")["receipt_date"], "2025-11-14")
        hotel = "Hotel\nChambre\nDépart: 14 novembre 2025\nDate de facturation\n14 novembre 2025\nDébits 18.00\nTotal 18.00"
        self.assertEqual(lodging_bill_date(hotel), ("2025-11-14", "hotel_bill"))
        self.assertIsNone(lodging_bill_date(hotel.replace("facturation\n14", "facturation\n13")))
        self.assertIsNone(lodging_bill_date("Confirmation de réservation\n" + hotel))

    def test_weaker_roles_stay_suggestions(self):
        for text, basis in (("Fecha de emisión: 14 de noviembre de 2025", "invoice"),
                            ("Rechnungsdatum\n14.11.2025 09:30", "invoice"),
                            ("Дата счёта: 14 ноября 2025 г.", "invoice"),
                            ("日期：２０２５年１１月１４日", "document"),
                            ("Fecha: 14/11/2025", "document")):
            with self.subTest(text=text):
                result = scan(text, "shop.jpg")
                self.assertEqual(result["receipt_date"], "2025-11-14")
                self.assertEqual(result["date_basis"], basis)
                self.assertEqual(result["date_source"], "transcription_unverified")
                self.assertTrue(_receipt_scan_outcome(result)[1])
                self.assertEqual(scan(text + "\nDate de paiement: 12 novembre 2025")["receipt_date"], "2025-11-12")

    def test_structured_payments_share_date_parser_and_reject_conflicts(self):
        for text in (
            "Merchant: Printer\nInk EUR 18.00\nTotal EUR 18.00\n14 ноября 2025 г.\nPayment EUR 18.00",
            "Supplier: Printer\n13 de noviembre de 2025 Ink EUR 18.00\n"
            "14 de noviembre de 2025 Card payment -EUR 18.00\nBalance EUR 0.00",
            "Your payment of EUR 18.00 to Printer was received.\nPrinter\n"
            "Date de paiement : 14 novembre 2025 à 11h50\n450100 Ink EUR 18.00",
            "Merchant: Printer\nInk EUR 18.00\nTotal EUR 18.00\nPayments\nVisa **3534 EUR 18.00\n"
            "2025年11月14日(金) 16:30",
        ):
            with self.subTest(text=text):
                self.assertEqual(structured_receipt(text)["receipt_date"], "2025-11-14")
                self.assertIsNone(structured_receipt(text + "\nFecha de pago: 15/11/2025"))

    def test_timestamp_adjacent_to_another_labeled_column_keeps_date_checks(self):
        def read(value):
            return printed_purchase_date("Date de paiement: " + value, allow_timestamp=False)

        self.assertEqual(read("14 novembre 2025 à 11h50 Référence: XXXX7654"), "2025-11-14")
        self.assertFalse(read("03/04/2025 Reference: ****0077"))
        self.assertFalse(read("2025-11-14 Thursday Reference: ****0077"))
        self.assertFalse(read("2025-11-14 Payment date: 2025-11-15"))
        self.assertFalse(read("2025-11-14 Reference: ****0077\nPayment date: 2025-11-15"))

    def test_structured_cells_use_printed_order_and_preserve_ambiguity(self):
        text = "Merchant: Printer\nInk EUR 18.00\nTotal EUR 18.00\nPagos\nVisa **3534 EUR 18.00\n03/04/2025"
        self.assertIsNone(structured_receipt(text))
        for header, day in (("Formato de fecha: DD/MM/AAAA", "2025-04-03"), ("Locale: en-US", "2025-03-04")):
            self.assertEqual(structured_receipt(header + "\n" + text)["receipt_date"], day)
        self.assertIsNone(structured_receipt(text + "\n14 de noviembre de 2025"))

    def test_saved_searchable_documents_do_not_need_ocr_or_rewrite_manual_edits(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(local_receipts, "_recognize_photo") as ocr:
            pdf_path = Path(tmp) / "store.pdf"
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((45, 80), "Fecha de venta\n14 de noviembre de 2025")
                pdf.save(pdf_path)
            html = Path(tmp) / "subscription.htm"
            html.write_text("<p>Rechnungsdatum: 14.11.2025</p>", encoding="utf-8")
            for path, source in ((pdf_path, "original"), (html, "transcription_unverified")):
                saved = {"vendor": "Printer", "receipt_date": ""}
                result = _saved_date_evidence(saved, str(path), "")
                self.assertEqual((result["receipt_date"], result["date_source"]), ("2025-11-14", source))
                self.assertFalse(saved["receipt_date"])
                for flag in ("incomplete_pages", "date_edited", "transaction_canceled"):
                    edited = {**saved, flag: True}
                    self.assertEqual(_saved_date_evidence(edited, str(path), ""), edited)
            ocr.assert_not_called()

    def test_matching_can_recover_a_missing_photo_date_without_a_transcription(self):
        with patch.object(local_receipts, "read_receipt_text", return_value="Fecha de factura: 14/11/2025"):
            result = local_receipts.recover_printed_match_fields(
                Path("store.jpg"), {"vendor": "Printer"}, needs_date=True, needs_total=False,
            )
        self.assertEqual(result["receipt_date"], "2025-11-14")
        self.assertEqual(result["transaction_date"], "2025-11-14")
        self.assertEqual(result["date_source"], "transcription_unverified")
