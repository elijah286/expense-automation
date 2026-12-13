"""Ride dates use the printed service role and calendar evidence across providers."""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pymupdf
from babel.dates import format_date, format_datetime

import local_receipts
from matching.receipt_dates import suggested_ride_date
from web.service import _receipt_scan_outcome, _saved_date_evidence


def scan(text, *, literal=None, filename="transfer.pdf"):
    fields = local_receipts._merge_pages([{"vendor": "Example Cars", "receipt_date": literal}])
    fields["source_file"] = filename
    return local_receipts._with_printed_facts(Path(filename), fields, text, lambda _: None)


class RideDateTests(unittest.TestCase):
    def test_local_date_styles_and_weekdays(self):
        labels = {
            "en_US": "Ride info", "en_GB": "Pickup date", "es_ES": "Fecha del viaje",
            "es_MX": "Información del viaje", "fr_FR": "Détails de la course", "de_DE": "Fahrtdatum",
            "it_IT": "Dettagli del viaggio", "pt_BR": "Informações da corrida", "pt_PT": "Data da viagem",
            "nl_NL": "Ritgegevens", "ca_ES": "Data del trajecte", "pl_PL": "Data przejazdu",
            "cs_CZ": "Datum jízdy", "sv_SE": "Resedatum", "nb_NO": "Reisedato", "da_DK": "Rejsedato",
            "fi_FI": "Matkan tiedot", "ru_RU": "Дата поездки", "uk_UA": "Деталі поїздки",
            "ja_JP": "乗車日", "zh_CN": "行程信息", "zh_TW": "行程資訊", "ko_KR": "탑승 일시",
            "ar_EG": "تفاصيل الرحلة", "hi_IN": "यात्रा की तारीख", "th_TH": "วันที่เดินทาง",
            "tr_TR": "Yolculuk tarihi", "el_GR": "Ημερομηνία διαδρομής", "he_IL": "תאריך הנסיעה",
            "id_ID": "Tanggal perjalanan", "vi_VN": "Ngày đón", "ms_MY": "Tarikh perjalanan",
            "ro_RO": "Data călătoriei", "hu_HU": "Utazás dátuma", "bn_IN": "যাত্রার তারিখ",
            "ta_IN": "பயண தேதி",
        }
        stamp = datetime(2025, 11, 14, 16, 30)
        for locale, label in labels.items():
            for value in (format_date(stamp, "medium", locale=locale), format_date(stamp, "long", locale=locale),
                          format_date(stamp, "full", locale=locale), format_datetime(stamp, "medium", locale=locale)):
                with self.subTest(locale=locale, value=value):
                    self.assertEqual(suggested_ride_date(f"Locale: {locale}\n{label}: {value}"), "2025-11-14")

    def test_separators_clocks_digits_and_independent_language_evidence(self):
        for text in (
            "Fecha del viaje\n\n14 de noviembre de 2025 a las 09:30",
            "INFORMACION DEL VIAJE: 14/11/25", "Détails du trajet : vendredi 14 novembre 2025 à 11h30",
            "Fahrtdetails – 14.11.2025, 09:30 Uhr", "Data da corrida: 14/11/2025 às 18:00",
            "Pick-up date & time: November 14th, 2025 11:50 AM", "Trip details | 11-14-2025 (Fri)",
            "Ritdatum: 14 november 2025, vrijdag", "Дата поездки: 14 ноября 2025 г. в 12:30",
            "行程详情：２０２５年１１月１４日（星期五） １６:００", "乗車日時 2025年11月14日(金) 9:30",
            "تاريخ الرحلة: الجمعة، ١٤ نوفمبر ٢٠٢٥", "यात्रा की तिथि: १४/११/२०२५",
            "탑승 정보\n2025년 11월 14일 (금) 오후 4:30", "Fecha de recogida: 2025-11-14T23:55:01-03:00",
            "Дата поездки: 14.11.2025\nTrip date: November 14, 2025",
            "Detalles del viaje\nFecha del viaje: 14 de noviembre de 2025",
            "Détails du trajet / Trip details: November 14, 2025",
            "行程資訊\n日期：2025年11月14日", "Detalles del viaje\nFecha: 14/11/2025",
        ):
            with self.subTest(text=text):
                self.assertEqual(suggested_ride_date(text), "2025-11-14")

    def test_numeric_order_uses_printed_format_or_seller_not_heading_or_destination(self):
        for text, expected in (
            ("Fecha del viaje: 03/04/2025", ""),
            ("Trip details: 03/04/2025\nCountry: US", ""),
            ("Trip details: 03/04/2025\nTotal USD 5.00", ""),
            ("Locale: en-US\nFecha del viaje: 03/04/2025", "2025-03-04"),
            ("País: MX\nTrip date: 03/04/2025", "2025-04-03"),
            ("Fahrtdatum (TT.MM.JJJJ): 03.04.2025", "2025-04-03"),
            ("Data della corsa (GG/MM/AAAA): 03/04/2025", "2025-04-03"),
            ("Date de prise en charge [JJ/MM/AAAA] : 03/04/2025", "2025-04-03"),
            ("乗車日 (YY/MM/DD): 25/11/14", "2025-11-14"),
            ("Formato de fecha: MM/DD/AAAA\nDetalles del viaje: 03/04/25", "2025-03-04"),
            ("Ride date: 03/04/25\nFecha del viaje: 3 de abril de 2025", "2025-04-03"),
            ("Date format: DD/MM/YYYY\nTrip date (MM/DD/YYYY): 03/04/2025", ""),
            ("Country: US\nCountry: GB\nRide date: 03/04/2025", ""),
        ):
            with self.subTest(text=text):
                self.assertEqual(suggested_ride_date(text), expected)

    def test_ambiguous_or_conflicting_ride_cannot_be_resolved_by_model_or_camera(self):
        for text in (
            "Date du trajet: 03/04/2025", "Fecha del viaje: 31/02/2025",
            "Ride date: 14/11/2025, Sat", "Détails du trajet: jeudi 14 novembre 2025",
            "Detalles del viaje: 14/11/2025\nViaje cancelado",
            "行程日期：2025年11月14日\n行程已取消", "乗車日 2025年11月14日(木)",
            "Ride date: 14/11/2025\nДата поездки: 15.11.2025",
        ):
            with self.subTest(text=text), patch.object(local_receipts, "photo_taken_date", return_value="2025-04-03"):
                self.assertFalse(suggested_ride_date(text))
                self.assertFalse(scan(text, literal="2025-04-03")["receipt_date"])
        for text in ("Date de réservation: 14/11/2025", "Fecha de impresión\n14/11/2025",
                     "Abfahrt: 14.11.2025", "Arrival\n14 November 2025", "Trip ID: 20251114"):
            self.assertFalse(suggested_ride_date(text))

    def test_ride_timestamp_never_becomes_verified_payment_on_photos_or_pdfs(self):
        text = "Información del viaje\n14/11/2025 14:30"
        for filename in ("taxi.jpg", "transfer.pdf"):
            with self.subTest(filename=filename):
                result = scan(text, filename=filename)
                self.assertEqual(result["receipt_date"], "2025-11-14")
                self.assertEqual(result["date_basis"], "ride")
                self.assertEqual(result["date_source"], "transcription_unverified")
                self.assertTrue(_receipt_scan_outcome(result)[1])
                for payment in ("Fecha de pago: 12/11/2025", "Date de paiement: 12 novembre 2025",
                                "支付日期：2025年11月12日", "Ödeme tarihi: 12 Kasım 2025",
                                "Дата оплаты: 12 ноября 2025 г.", "Date de paiement: 12 novembre 2025 à 13h40"):
                    paid = scan("Locale: es-ES\n" + text + "\n" + payment, filename=filename)
                    self.assertEqual(paid["receipt_date"], "2025-11-12")
                    self.assertEqual(paid["date_source"], "original")

    def test_existing_searchable_pdf_uses_the_same_rules_without_ocr(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(local_receipts, "_recognize_photo") as ocr:
            path = Path(temp) / "transfer.pdf"
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((45, 80), "Détails du trajet\n14 novembre 2025")
                pdf.save(path)
            saved = {"receipt_date": "", "vendor": "Test", "date_source": "unresolved"}
            result = _saved_date_evidence(saved, str(path), "")
            self.assertEqual(result["receipt_date"], "2025-11-14")
            self.assertEqual(result["date_basis"], "ride")
            self.assertEqual(saved["receipt_date"], "")
            ocr.assert_not_called()
