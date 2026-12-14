import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pymupdf
from PIL import ExifTags, Image, ImageDraw, ImageFont

from expense_lines_cache import (
    load_analyses_snapshot, load_receipt_line_matches, save_analyses_snapshot, save_expense_lines_cache,
)
from local_qwen import (
    LOCAL_MODEL_NAME, LocalScanCancelled, _Asset, _download, _read_image, _unpack_runtime, install_local_qwen,
)
from local_receipts import (
    _TextSpan, _layout_receipt_text, _merge_pages, analyze_receipts_locally, recover_printed_match_fields,
    recover_purchase_date, reread_receipt_for_matching,
)
from matching.pipeline import receipt_match_evidence
from matching.receipt_dates import printed_purchase_date, read_printed_date
from persistence.atomic_json import atomic_write_json
from receipt_ai import ReceiptAIConfig
from web.service import ExpenseService


_RECEIPT = {
    "vendor": "Sample Cafe", "receipt_date": "March 19, 2026",
    "total_amount": 18.50, "currency": "USD",
    "card_charged_amount": None, "card_charged_currency": None,
}


class LocalReceiptTests(unittest.TestCase):
    def test_translation_follows_the_original_vendor_across_scan_pages(self):
        cover = {**_RECEIPT, "vendor": None, "vendor_english": "Unverified seller"}
        printed = {**_RECEIPT, "vendor": "東京茶館", "vendor_english": "Tokyo Tea House"}
        receipt = _merge_pages([cover, printed])
        self.assertEqual(receipt["vendor"], "東京茶館")
        self.assertEqual(receipt["vendor_english"], "Tokyo Tea House")
        self.assertEqual(receipt["total_amount"], 18.50)

        conflicting = {**printed, "vendor": "京都茶館", "vendor_english": "Kyoto Tea House"}
        receipt = _merge_pages([printed, conflicting])
        self.assertFalse(receipt["vendor"])
        self.assertNotIn("vendor_english", receipt)

    def test_deskewed_payment_columns_are_read_as_label_and_value_pairs(self):
        labels = ("Subtotal", "Tax", "Dine In Total", "Tip", "Total")
        amounts = ("28.30", "1.90", "30.20", "5.75", "35.95")
        cells = [_TextSpan(label, 0.12, 0.65 - n * 0.034, 0.22, 0.02) for n, label in enumerate(labels)]
        cells += [_TextSpan(amount, 0.64, 0.626 - n * 0.034, 0.08, 0.02) for n, amount in enumerate(amounts)]
        text = _layout_receipt_text(cells, -0.053)
        self.assertEqual(text.splitlines(), [f"{label} {amount}" for label, amount in zip(labels, amounts)])

    def test_final_tip_recovery_requires_consistent_same_currency_evidence(self):
        text = "Subtotal 28.30\nTax 1.90\nDine In Total 30.20\nTip 5.75\nTotal 35.95"
        receipt = {"currency": "USD", "total_amount": 30.20}
        cases = (
            (text, receipt, 35.95),
            (text.replace("35.95", "36.95"), receipt, 30.20),
            (text.replace("35.95", "EUR 35.95"), receipt, 30.20),
            (text, {**receipt, "card_charged_amount": 30.20, "card_charged_currency": "USD",
                    "explicit_card_charge": True}, 30.20),
        )
        for original, scan, total in cases:
            with self.subTest(original=original, scan=scan), patch("local_receipts.read_receipt_text", return_value=original):
                result = recover_printed_match_fields(Path("synthetic.jpg"), scan, needs_date=False, needs_total=True)
                self.assertEqual(result["total_amount"], total)
                self.assertEqual(bool(result.get("printed_total_verified")), total == 35.95)

    def test_split_photo_timestamp_uses_the_printed_seller_address_not_the_photo_date(self):
        header = "TEST CAFE\nRiverton, UT 84065\nOrder 17 03/07/2026\nGuests 2 12:28 PM"
        self.assertEqual(printed_purchase_date(header, allow_timestamp=True), "2026-03-07")
        self.assertEqual(printed_purchase_date(header.replace("Riverton, UT 84065", ""), allow_timestamp=True), "")
        self.assertIsNone(printed_purchase_date(header + "\nPrint date: 03/08/2026", allow_timestamp=True))

    def test_purchase_timestamp_survives_pos_labels_and_address_columns(self):
        cases = (
            ("Riverton, UT (801) 555-0100\n02/07/2026 10:34 AM", "2026-02-07"),
            ("100 Main St Feb 7,2026\nRiverton, UT 84065-1234 5:20PM", "2026-02-07"),
            ("Riverton, UT 84065\nTrans Time : 02/07/26 16:02:13", "2026-02-07"),
            ("Riverton, UT 84065\nTable 6 Check: 19\nOpen : 02/07/2025 08:05 AM", "2025-02-07"),
            ("Riverton, UT 84065\nCheck: 19\nOpen: 02/07/2026 11:57 PM\nTrans Time: 02/08/26 00:02:13",
             "2026-02-08"),
            ("Riverton, UT 84065\nOpen : 02/07/2025 08:05 AM", None),
            ("Riverton, UT 84065\nPrint Time : 02/07/26 16:02:13", None),
            ("Riverton, UT\n02/07/2026 10:34 AM", ""),
        )
        for header, expected in cases:
            with self.subTest(header=header):
                self.assertEqual(printed_purchase_date(header, allow_timestamp=True), expected)

    def test_local_scan_keeps_dollars_and_confirms_currency_from_printed_seller_location(self):
        cases = (
            ("Riverton, UT 84065\nTotal $18.50", "$", "USD"),
            ("Toronto, ON M5V 2T6\nTotal $18.50", "$", "CAD"),
            ("Country: Australia\nTotal $18.50", None, "AUD"),
            ("Country: Mexico\nTotal $18.50", "$", "MXN"),
            ("Country: Panama\nTotal $18.50", "$", ""),
            ("Locale: en-US\nBill to:\nRiverton, UT 84065\nTotal $18.50", "$", ""),
            ("Country: Canada\nRiverton, UT 84065\nTotal $18.50", "$", ""),
            ("Riverton, UT 84065\nTotal CAD 18.50", "$", "CAD"),
            ("Riverton, UT 84065\nTotal $18.50", "CAD", "CAD"),
            ("", "$", ""),
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "receipt.jpg"
            Image.new("RGB", (100, 150), "white").save(path)
            for text, scanned_currency, expected_currency in cases:
                parsed = {**_RECEIPT, "currency": scanned_currency, "merchant_country": "US"}
                with self.subTest(text=text, scanned_currency=scanned_currency), patch(
                    "local_receipts.local_reader", return_value=lambda *_: parsed,
                ), patch("local_receipts.supports_purchase_date_recovery", return_value=True), patch(
                    "local_receipts.read_receipt_text", return_value=text,
                ):
                    receipt, = analyze_receipts_locally(
                        [str(path)], root, on_status=lambda _: None, cancel_check=lambda: False,
                    )
                    self.assertEqual(receipt["currency"], expected_currency)
                    self.assertEqual(receipt["currency_symbol"], "$")
                    self.assertEqual(receipt["total_amount"], 18.50)
                    txn = {"amount": "18.50", "currency": "USD"}
                    self.assertEqual(receipt_match_evidence(txn, receipt).exact_amount, expected_currency == "USD")

    def test_scan_keeps_the_original_camera_date_separate_from_printed_date(self):
        header = "SAMPLE CAFE\nRiverton International Airport\nRiverton, UT\nTotal: USD 18.50"
        result = {
            **_RECEIPT, "receipt_date": "2022-01-01",
            "merchant_city": "Riverton", "merchant_region": "UT", "merchant_venue": "Riverton International Airport",
        }
        cases = (
            (header, "2026:03:20 10:11:12", "", "2026-03-20"),
            (f"{header}\nPurchase date: March 19, 2025", "2026:03:20 10:11:12", "2025-03-19", None),
            (header, None, "", None),
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "airport.jpg"
            for text, original_time, day, capture in cases:
                extracted = {**result, "receipt_date": result["receipt_date"] if original_time else None}
                with self.subTest(original_time=original_time, day=day), patch(
                    "local_receipts.local_reader", return_value=lambda *_: extracted,
                ), patch("local_receipts.supports_purchase_date_recovery", return_value=True), patch(
                    "local_receipts.read_receipt_text", return_value=text,
                ):
                    exif = Image.Exif()
                    exif[ExifTags.Base.DateTime] = "2026:11:01 11:11:11"
                    if original_time:
                        exif[ExifTags.Base.DateTimeOriginal] = original_time
                    Image.new("RGB", (100, 150), "white").save(path, exif=exif)
                    receipt, = analyze_receipts_locally(
                        [str(path)], Path(temp), on_status=lambda _: None, cancel_check=lambda: False,
                    )
                    self.assertEqual(receipt["receipt_date"], day)
                    self.assertEqual(receipt.get("photo_taken_date"), capture)
                    self.assertEqual(receipt["merchant_location"], {
                        "city": "Riverton", "region": "UT", "venue": "Riverton International Airport",
                    })

    def test_focused_reread_keeps_small_payment_text_larger_than_full_scan(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "long-receipt.png"
            original = Image.new("RGB", (850, 3000), "white")
            draw = ImageDraw.Draw(original)
            draw.rectangle((0, 0, 849, 250), fill="red")
            draw.rectangle((0, 2750, 849, 2999), fill="blue")
            original.save(path)
            observed = []

            def read(crop, _cancelled):
                with Image.open(crop) as image:
                    mid = image.width // 2
                    observed.append((image.width, image.getpixel((mid, 10)), image.getpixel((mid, image.height - 10))))
                return _RECEIPT

            with patch("local_receipts.local_reader", return_value=read), patch(
                "local_receipts.supports_purchase_date_recovery", return_value=False,
            ):
                analyze_receipts_locally([str(path)], Path(temp), on_status=lambda _: None, cancel_check=lambda: False)
                reread_receipt_for_matching(path, Path(temp), lambda: False, region="header")
                reread_receipt_for_matching(path, Path(temp), lambda: False, region="payment")
            full, header, payment = observed
            self.assertGreater(header[0], full[0] * 1.5)
            self.assertGreater(payment[0], full[0] * 1.5)
            self.assertGreater(header[1][0], 240)
            self.assertGreaterEqual(min(header[2]), 240)
            self.assertGreaterEqual(min(payment[1]), 240)
            self.assertGreater(payment[2][2], 240)

    def test_printed_tip_does_not_make_an_authorization_or_item_a_charge(self):
        merged = _merge_pages([{
            **_RECEIPT, "total_amount": 30, "subtotal": 24, "tax": 2, "tip_amount": 4,
            "pre_tip_amount": 26, "card_charged_amount": 26, "card_charged_currency": "USD",
            "card_charge_label": "Card payment",
            "card_payments": [
                {"amount": 26, "currency": "USD", "label": "Pre-tip amount"},
                {"amount": 4, "currency": "USD", "label": "Tip"},
            ],
        }])
        transaction = {"merchant_name": "Sample Cafe", "transaction_date": "2026-03-19", "currency": "USD"}
        self.assertEqual((merged["pre_tip_amount"], merged["tip_amount"]), (26, 4))
        for amount in (24, 26, 4):
            self.assertFalse(receipt_match_evidence({**transaction, "amount": amount}, merged).exact_amount)
        self.assertTrue(receipt_match_evidence({**transaction, "amount": 30}, merged).exact_amount)

    def test_card_charge_repeated_in_components_does_not_make_an_fx_conflict(self):
        scanned = _merge_pages([{
            **_RECEIPT, "currency": "EUR", "total_amount": 16.25,
            "card_charged_amount": 18.50, "card_charged_currency": "USD", "card_charge_label": "Card charged",
            "card_payments": [{"amount": 18.50, "currency": "USD", "label": "Card charged"}],
        }])
        transaction = {"merchant_name": "Sample Cafe", "transaction_date": "2026-03-19", "currency": "USD", "amount": 18.50}
        self.assertTrue(receipt_match_evidence(transaction, scanned).exact_amount)
        self.assertEqual(scanned["card_payments"], [])

    def test_conflicting_pages_leave_total_blank_for_review(self):
        merged = _merge_pages([_RECEIPT, {**_RECEIPT, "total_amount": 25.50}])
        self.assertEqual(merged["receipt_date"], "2026-03-19")
        self.assertIsNone(merged["total_amount"])
        self.assertEqual(merged["currency"], "")
        self.assertIn("verify", merged["notes"])

    def test_trip_distance_is_preserved_to_three_decimals_unless_pages_disagree(self):
        trip = {"receipt_date": "2026-07-12", "trip_miles": 10.125}
        merged = _merge_pages([{}, trip])
        self.assertEqual((merged["receipt_date"], merged["trip_miles"]), ("2026-07-12", 10.125))
        self.assertNotIn("trip_miles", _merge_pages([trip, {**trip, "trip_miles": 12}]))

    def test_local_scan_keeps_unambiguous_printed_dates_from_qwen(self):
        for raw, expected in (
            ("19.03.26 14:20", "2026-03-19"),
            ("9 Nov '26 4:32 PM", "2026-11-09"),
            ("19 MARCH\u201926 8:42AM", "2026-03-19"),
            ("29 Feb '26 4:32 PM", ""),
            ("12 de novembro de 2026", "2026-11-12"),
            ("12. März 2026", "2026-03-12"),
            ("12 марта 2026", "2026-03-12"),
            ("١٢ نوفمبر ٢٠٢٦", "2026-11-12"),
            ("２０２６年１１月１２日", "2026-11-12"),
            ("2026년 11월 12일", "2026-11-12"),
            ("03/04/26", ""),
            ("03.04.2026", ""),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(_merge_pages([{**_RECEIPT, "receipt_date": raw}])["receipt_date"], expected)

    def test_photo_date_recovery_does_not_mistake_print_times_for_purchases(self):
        for text in (
            "Print date\n03/19/2026 08:42AM",
            "03/04/2026 08:42AM",
            "03/19/2026 08:42AM\n03/20/2026 09:42AM",
            "REPRINT: 1\n19 MARCH '26 8:42AM",
            "19 MARCH '26 8:42AM\n**** REPRINT: 1 ****\n20 MARCH '26 9:42AM",
        ):
            with self.subTest(text=text):
                self.assertFalse(printed_purchase_date(text, allow_timestamp=True))
        self.assertEqual(
            printed_purchase_date("03/19/2026 08:42AM", allow_timestamp=True), "2026-03-19",
        )
        self.assertEqual(
            printed_purchase_date(
                "19 MARCH '26 8:42AM\n**** REPRINT: 1 ****\n19 MARCH '26 8:42AM", allow_timestamp=True,
            ),
            "2026-03-19",
        )

    def test_numeric_receipt_date_uses_printed_format_or_seller_locale_not_currency(self):
        seller = "Example restaurant\nRFC: ZZZ010101XX0\nC.P. 12345"
        stamp = "12/11/2026 08:10:26 AM"
        examples = (
            (f"{seller}\nFOLIO: 100\n{stamp}", "2026-11-12"),
            ("Example restaurant\nRFC: ZZZ010101XX0\nMexico\nPurchase date: 12/11/2026", "2026-11-12"),
            (f"Country: United States\n{stamp}\nTOTAL EUR 84.50", "2026-12-11"),
            (f"Country: GB\n{stamp}\nTOTAL JPY 2500", "2026-11-12"),
            (f"País: Brasil\n{stamp}", "2026-11-12"),
            (f"Land: Deutschland\n{stamp}", "2026-11-12"),
            (f"Locale: en-IN\n{stamp}", "2026-11-12"),
            ("Country: JP\n購入日: 2026年11月12日", "2026-11-12"),
            ("Country: JP\nPurchase date (YY/MM/DD): 26/11/12", "2026-11-12"),
            ("Date d'achat (JJ/MM/AAAA): 12/11/2026", "2026-11-12"),
            ("Datumsformat: TT.MM.JJJJ\nKaufdatum: 12.11.2026", "2026-11-12"),
            ("Country: JP\nPurchase date: 26/11/12", ""),
            ("Country: CA\nPurchase date: 12/11/2026", ""),
            (f"Locale: en-US\nCountry: GB\n{stamp}", ""),
            (f"Country: US\nCountry: GB\n{stamp}", ""),
            (f"Example restaurant\nTOTAL MXN 375.00\n{stamp}", ""),
            (f"Example restaurant\nRFC: ZZZ010101XX0\n{stamp}", ""),
            (f"Example restaurant\nBill to:\nRFC: ZZZ010101XX0\nC.P. 12345\n{stamp}", ""),
            (f"Example restaurant\nBill to:\nCountry: US\n{stamp}", ""),
            (f"{seller}\nDate format: MM/DD/YYYY\n{stamp}", "2026-12-11"),
            (f"Date format: MM/DD/YYYY\nDate format: DD/MM/YYYY\n{stamp}", ""),
            (f"{seller}\nPrint date\n{stamp}", ""),
            ("打印日期\n２０２６年１１月１２日 08:10:26", ""),
        )
        for text, expected in examples:
            with self.subTest(text=text):
                self.assertEqual(printed_purchase_date(text, allow_timestamp=True) or "", expected)

    def test_clock_can_rule_out_future_dates_without_overriding_the_printed_format(self):
        with patch("matching.receipt_dates.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2025, 4, 20, tzinfo=timezone.utc)
            self.assertEqual(read_printed_date("05/04/25"), "2025-04-05")
            us = "Country: US\nPurchase date: 05/04/25"
            self.assertEqual(printed_purchase_date(us, allow_timestamp=False), "")
            self.assertEqual(printed_purchase_date(us.replace("US", "GB"), allow_timestamp=False), "2025-04-05")

            clock.now.return_value = datetime(2025, 5, 3, 23, 30, tzinfo=timezone.utc)
            self.assertEqual(printed_purchase_date(us, allow_timestamp=False), "2025-05-04")
            self.assertEqual(read_printed_date("05/04/25"), "")
            self.assertEqual(read_printed_date("2018-04-05"), "2018-04-05")

    def test_two_plausible_past_years_are_not_resolved_by_recency(self):
        text = "Country: JP\nPurchase date: 17/01/25"
        with patch("matching.receipt_dates.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2024, 6, 1, tzinfo=timezone.utc)
            self.assertEqual(printed_purchase_date(text, allow_timestamp=False), "2017-01-25")
            clock.now.return_value = datetime(2026, 6, 1, tzinfo=timezone.utc)
            self.assertEqual(printed_purchase_date(text, allow_timestamp=False), "")

    def test_written_month_or_repeat_date_can_resolve_otherwise_ambiguous_dates(self):
        examples = (
            ("Purchase date: 12/11/2026\nDate de paiement: 12 novembre 2026", "2026-11-12"),
            ("Purchase date: 12/11/2026\nDate de paiement: 10 novembre 2026", ""),
            ("Locale: en-GB\nPurchase date: 19 MAR'26", "2026-03-19"),
            ("Locale: teo-UG\nPurchase date: 19 MAR'26", "2026-05-19"),
            ("Purchase date: 19 MAR'26", "2026-03-19"),
            ("19 MAR'26 08:42AM", ""),
        )
        for text, expected in examples:
            with self.subTest(text=text):
                self.assertEqual(printed_purchase_date(text, allow_timestamp=True), expected)

    @unittest.skipUnless(sys.platform in {"darwin", "win32"}, "Uses on-device text recognition")
    def test_recovers_printed_timestamp_from_a_photo_without_qwen(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "receipt.png"
            image = Image.new("RGB", (1000, 450), "white")
            ImageDraw.Draw(image).multiline_text(
                (35, 40), "RIVER CAFE\n03/19/2026 08:42AM\nTOTAL USD 18.50",
                font=ImageFont.load_default(size=52), fill="black", spacing=22,
            )
            image.save(path)
            self.assertEqual(recover_purchase_date(path), "2026-03-19")

    def test_matching_repairs_existing_scan_only_when_merchant_and_charge_agree(self):
        for targeted in (False, True):
            with self.subTest(targeted=targeted), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                path = root / "receipt.pdf"
                with pymupdf.open() as pdf:
                    pdf.new_page().insert_text((55, 55), "Purchase date: 2026-03-19")
                    pdf.save(path)
                initial = {
                    **_RECEIPT, "source_file": str(path), "analysis_source": "local",
                    "receipt_date": "", "notes": "On-device Qwen scan: verify purchase date manually.",
                }
                unrelated = {**initial, "source_file": str(root / "other.pdf"), "vendor": "Another Store"}
                save_analyses_snapshot(root, [initial, unrelated])
                save_expense_lines_cache(root, [{
                    "line_id": "match", "merchant_name": "SQ SAMPLE CAFE", "transaction_date": "2026-03-19",
                    "amount": "18.50", "currency": "USD",
                }])
                service = ExpenseService(root)
                ai = ReceiptAIConfig(LOCAL_MODEL_NAME, "", mode="local")
                with patch("local_receipts.recover_purchase_date", wraps=recover_purchase_date) as recover:
                    result = (
                        service.rescan_lines_for_match(["match"], ai=ai) if targeted
                        else service.run_full_matching_pipeline(ai=ai)
                    )
                    recover.assert_called_once_with(path)
                self.assertEqual((result["deterministic_updated"], result["llm_updated"]), (1, 0))
                repaired, unchanged = load_analyses_snapshot(root)
                self.assertEqual(repaired["receipt_date"], "2026-03-19")
                self.assertNotIn("verify purchase date", repaired["notes"])
                self.assertEqual(unchanged, unrelated)
                self.assertEqual(load_receipt_line_matches(root)["match"]["best_receipt"], str(path))

    def test_searchable_pdf_can_recover_an_explicit_purchase_date_without_another_model_call(self):
        primary = {**_RECEIPT, "receipt_date": None}
        cases = (
            ("Date de paiement: 19.03.26\nPrint date: 2026-03-21", "2026-03-19"),
            ("Example cafe\nRFC: ZZZ010101XX0\nC.P. 12345\nFecha de compra: 12/11/2026", "2026-11-12"),
            ("Country: United States\nPurchase date: 12/11/2026", "2026-12-11"),
            ("Purchase date: 03/04/26", ""),
            ("Print date: 2026-03-19", ""),
            ("Date paid: 2026-03-19\nSale date: 2026-03-20", ""),
            ("TransactionDate:\n06/APR/2025 23:43:33 (PDT)\nReceiptGeneratedOn: 22/MAY/2025 07:47:39 PDT",
             "2025-04-06"),
        )
        with tempfile.TemporaryDirectory() as temp:
            for index, (text, expected_date) in enumerate(cases):
                path = Path(temp) / f"demo-{index}.pdf"
                with pymupdf.open() as pdf:
                    pdf.new_page().insert_text((50, 60), text)
                    pdf.save(path)
                with self.subTest(text=text), patch("local_receipts.local_reader") as factory:
                    factory.return_value.return_value = primary
                    receipt, = analyze_receipts_locally(
                        [str(path)], Path(temp), on_status=lambda _: None, cancel_check=lambda: False,
                    )
                    self.assertEqual(receipt["receipt_date"], expected_date)
                    self.assertEqual(receipt["total_amount"], primary["total_amount"])
                    factory.return_value.assert_called_once()

    def test_local_scan_does_not_promote_labeled_generation_date(self):
        with tempfile.TemporaryDirectory() as temp, patch("local_receipts.local_reader") as factory:
            path = Path(temp) / "receipt.pdf"
            with pymupdf.open() as document:
                document.new_page().insert_text(
                    (50, 60), "Sample Shop\nReceiptGeneratedOn:\n22/MAY/2025 07:47:39 IST",
                )
                document.save(path)
            factory.return_value.return_value = {**_RECEIPT, "receipt_date": "22/MAY/2025 07:47:39 IST"}
            receipt, = analyze_receipts_locally(
                [str(path)], Path(temp), on_status=lambda _: None, cancel_check=lambda: False,
            )
            self.assertFalse(receipt["receipt_date"])

    @unittest.skipUnless(sys.platform in {"darwin", "win32"}, "Uses on-device text recognition for PDF image pages")
    def test_mixed_pdf_uses_ocr_for_an_image_page_and_keeps_the_text_page(self):
        with tempfile.TemporaryDirectory() as temp, patch("local_receipts.local_reader") as factory:
            root = Path(temp)
            photo = root / "page.png"
            image = Image.new("RGB", (1050, 450), "white")
            ImageDraw.Draw(image).multiline_text(
                (35, 40), "RIVER CAFE\nAMOUNT PAID GBP 18.50",
                font=ImageFont.load_default(size=52), fill="black", spacing=22,
            )
            image.save(photo)
            path = root / "mixed.pdf"
            with pymupdf.open() as document:
                document.new_page().insert_text((55, 60), "Merchant: River Cafe\nPurchase date: 2025-03-19")
                image_page = document.new_page(width=525, height=225)
                image_page.insert_image(image_page.rect, filename=photo)
                self.assertFalse(image_page.get_text().strip())
                document.save(path)
            factory.return_value.return_value = {"purchase_facts": []}
            receipt, = analyze_receipts_locally([str(path)], root, on_status=lambda _: None, cancel_check=lambda: False)
        self.assertEqual((receipt["vendor"], receipt["receipt_date"]), ("River Cafe", "2025-03-19"))
        self.assertEqual((receipt["total_amount"], receipt["currency"]), (18.50, "GBP"))

    def test_local_html_scan_recovers_printed_payment_and_matches_the_original(self):
        html = b"""<h1>Sample Cafe</h1>
            <p>Print date: 2026-03-20</p>
            <table><tr><td>Purchase date:</td><td>2026-03-19</td></tr>
            <tr><td>Total</td><td>EUR 16.25</td></tr>
            <tr><td>Paid by card</td><td>USD 18.50</td></tr></table>"""

        def read(picture, _cancelled):
            with Image.open(picture) as page:
                self.assertEqual(page.format, "JPEG")
            return {**_RECEIPT, "receipt_date": None, "total_amount": 16.25, "currency": "EUR"}

        with tempfile.TemporaryDirectory() as temp, patch(
            "local_receipts.local_reader", return_value=read,
        ), patch("browser_automation.build_openai_client") as cloud:
            root = Path(temp)
            service = ExpenseService(root)
            source = service.import_uploaded_content("receipt.htm", html)
            save_expense_lines_cache(root, [{
                "line_id": "card", "merchant_name": "Sample Cafe", "transaction_date": "2026-03-19",
                "amount": "18.50", "currency": "USD",
            }])
            ai = ReceiptAIConfig(LOCAL_MODEL_NAME, "", mode="local")
            self.assertEqual(service.analyze_receipts(ai=ai), {"analyzed": 1})
            receipt, = load_analyses_snapshot(root)
            self.assertEqual(
                (receipt["source_file"], receipt["receipt_date"], receipt["card_charged_amount"],
                 receipt["card_charged_currency"]),
                (source, "2026-03-19", 18.50, "USD"),
            )
            self.assertEqual(service.run_full_matching_pipeline(ai=ai)["deterministic_updated"], 1)
            self.assertEqual(load_receipt_line_matches(root)["card"]["best_receipt"], source)
            cloud.assert_not_called()

    def test_printed_facts_recover_a_separate_card_payment_without_guessing_dates_or_fx(self):
        extraction = {
            **_RECEIPT, "receipt_date": "2026-04-03", "total_amount": 63.50,
            "merchant_city": "Riverton", "merchant_region": "UT",
        }
        cases = (
            ("2026/03/19", "Paid by card USD 38.50", "2026-03-19", (38.50, "USD")),
            ("03/04/26", "Card charged EUR 28,75", "", (28.75, "EUR")),
            ("2026.03.19", "Estimated card charge USD 38.50", "2026-03-19", (None, None)),
            ("2026-03-19", "Paid by card USD 38.50\nCard charge USD 25.00", "2026-03-19", (None, None)),
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for i, (day, label, expected_day, charge) in enumerate(cases):
                path = root / f"receipt-{i}.pdf"
                with pymupdf.open() as pdf:
                    pdf.new_page().insert_text((55, 55), f"SAMPLE CAFE\nRiverton, UT\nPurchase date: {day}\n{label}")
                    pdf.save(path)
                with self.subTest(label=label, day=day), patch("local_receipts.local_reader") as model:
                    model.return_value.return_value = extraction
                    receipt, = analyze_receipts_locally(
                        [str(path)], root, on_status=lambda _: None, cancel_check=lambda: False,
                    )
                    self.assertEqual(receipt["receipt_date"], expected_day)
                    self.assertEqual(receipt["total_amount"], 63.50)
                    self.assertEqual((receipt.get("card_charged_amount"), receipt.get("card_charged_currency")), charge)
                    self.assertEqual(receipt["merchant_location"], {"city": "Riverton", "region": "UT"})
                    if "\nCard charge" in label:
                        evidence = receipt_match_evidence({
                            "merchant_name": "Sample Cafe", "transaction_date": expected_day,
                            "amount": "63.50", "currency": "USD",
                        }, receipt)
                        self.assertIsNone(evidence.amount_delta, "The overall total cannot resolve a conflicting payment")

    def test_multi_image_jpeg_uses_its_visible_primary_frame(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "photo.jpeg"
            primary = Image.new("RGB", (240, 120), "red")
            auxiliary = Image.new("RGB", (120, 60), "blue")
            primary.save(path, format="MPO", save_all=True, append_images=[auxiliary])
            with Image.open(path) as original:
                self.assertEqual(original.n_frames, 2)

            def read(picture, cancelled):
                with Image.open(picture) as rendered:
                    red, green, blue = rendered.getpixel((40, 40))
                    self.assertGreater(red, 200)
                    self.assertLess(blue, 20)
                return _RECEIPT

            with patch("local_receipts.local_reader", return_value=read):
                receipt, = analyze_receipts_locally(
                    [str(path)], Path(temp), on_status=lambda _: None, cancel_check=lambda: False,
                )
            self.assertEqual(receipt["analysis_model"], LOCAL_MODEL_NAME)
            self.assertEqual(receipt["total_amount"], 18.50)

    def test_on_device_scan_and_matching_never_call_openai(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"OPENAI_API_KEY": ""}), patch(
            "keychain_credentials.get_keychain_openai_key", return_value="",
        ), patch("keychain_credentials.get_oracle_credentials", return_value={}), patch(
            "browser_automation.analyze_receipts_with_llm",
            side_effect=AssertionError("On-device must not upload a receipt"),
        ), patch(
            "receipt_matching.build_openai_client",
            side_effect=AssertionError("On-device must not send transaction data"),
        ):
            root = Path(temp)
            source = root / "synthetic.pdf"
            with pymupdf.open() as document:
                for text in ("Sample Cafe", "Amount paid USD 18.50"):
                    document.new_page().insert_text((55, 55), text)
                document.save(source)

            seen = []

            def read(picture, cancelled):
                with Image.open(picture) as image:
                    self.assertLessEqual(max(image.size), 1700)
                seen.append(picture)
                return _RECEIPT

            svc = ExpenseService(root / "app")
            svc.save_settings(oracle_url="https://oracle.example.test", approver="Demo", receipt_mode="local")
            self.assertTrue(svc.credentials_ready())
            self.assertEqual(svc.missing_credentials(), [])
            svc.import_receipt_files([str(source)])
            with patch("local_receipts.local_reader", return_value=read):
                self.assertEqual(svc.analyze_receipts(), {"analyzed": 1})
            self.assertEqual(len(seen), 2)
            self.assertFalse(seen[0].exists())
            receipt, = load_analyses_snapshot(svc.app_dir)
            self.assertEqual(receipt["analysis_source"], "local")
            self.assertEqual(receipt["total_amount"], 18.50)

            line = {
                "line_id": "match", "merchant_name": "Sample Cafe", "transaction_date": "2026-03-19",
                "amount": "18.50", "currency": "USD",
            }
            save_expense_lines_cache(svc.app_dir, [
                line, {**line, "line_id": "unmatched", "merchant_name": "Different Cafe"},
            ])
            expected = {"deterministic_updated": 1, "llm_updated": 0, "total": 2}
            self.assertEqual(svc.run_full_matching_pipeline(), expected)
            self.assertEqual(svc.rescan_lines_for_match(["unmatched"]), {"deterministic_updated": 0, "llm_updated": 0})
            matches = load_receipt_line_matches(svc.app_dir)
            self.assertEqual(matches["match"]["best_receipt"], receipt["source_file"])
            self.assertIsNone(matches["unmatched"]["best_receipt"])
            self.assertEqual(matches["unmatched"]["decision"], "no_match")

    def test_missing_model_has_an_actionable_error_without_cloud_fallback(self):
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.analyze_receipts_with_llm", side_effect=AssertionError("Unexpected cloud scan"),
        ), patch("web.service.ExpenseService._get_openai_key", return_value=""):
            root = Path(temp)
            source = root / "synthetic.png"
            Image.new("RGB", (200, 320), "white").save(source)
            svc = ExpenseService(root / "app")
            svc.save_settings(receipt_mode="local")
            svc.import_receipt_files([str(source)])
            self.assertIn("Install the Qwen model in Settings", svc.analyze_receipts()["error"])
            self.assertEqual(load_analyses_snapshot(svc.app_dir), [])

    def test_local_matching_enriches_a_receipt_and_categorizes_a_receipt_missing_line(self):
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", side_effect=AssertionError("Must stay on this device"),
        ):
            root = Path(temp)
            source = root / "synthetic.png"
            Image.new("RGB", (240, 160), "white").save(source)
            svc = ExpenseService(root / "app")
            atomic_write_json(svc._settings_path(), {
                "receipt_mode": "local",
                "portal_expense_types": ["Employee meals", "Parking"],
            })
            svc.import_receipt_files([str(source)])
            with patch("local_receipts.local_reader", return_value=lambda *_: _RECEIPT):
                svc.analyze_receipts()

            line = {
                "line_id": "meal", "merchant_name": "Sample Cafe", "transaction_date": "2026-03-19",
                "amount": "18.50", "currency": "USD",
            }
            save_expense_lines_cache(svc.app_dir, [
                line, {**line, "line_id": "parking", "merchant_name": "Airport Parking"},
            ])
            svc.mark_receipt_missing("parking")

            def local_reader(_app_dir, *, prompt, schema):
                self.assertIn("Employee meals", prompt)

                def infer(picture, _cancelled):
                    if picture is None:
                        self.assertNotIn("description", schema["properties"])
                        self.assertIn("Airport Parking", prompt)
                        return {"expense_type": "Parking"}
                    self.assertTrue(picture.is_file())
                    self.assertIn("city or county", prompt)
                    return {"expense_type": "Employee meals", "description": "Dinner at Sample Cafe in Munich"}

                return infer

            with patch("local_receipts.local_reader", side_effect=local_reader):
                svc.run_full_matching_pipeline()
            matches = load_receipt_line_matches(svc.app_dir)
            self.assertEqual(matches["meal"]["suggested_expense_type"], "Employee meals")
            self.assertEqual(matches["meal"]["rich_description"], "Dinner at Sample Cafe in Munich")
            self.assertEqual(matches["parking"]["suggested_expense_type"], "Parking")
            self.assertIsNone(matches["parking"]["best_receipt"])
            self.assertNotIn("rich_description", matches["parking"])

    def test_text_only_inference_uses_the_offline_runtime_chat(self):
        schema = {"type": "object", "properties": {"expense_type": {"type": "string"}}}
        with tempfile.TemporaryDirectory() as temp, patch("local_qwen.subprocess.Popen") as popen:
            process = popen.return_value.__enter__.return_value
            process.communicate.return_value = (
                'Starting chat\n> Categorize this charge\n\n{"expense_type":"Parking"}/\b/exit\n\n> ', "",
            )
            process.poll.return_value = process.returncode = 0
            self.assertEqual(
                _read_image(Path(temp), None, lambda: False, prompt="Categorize\nthis charge", schema=schema),
                {"expense_type": "Parking"},
            )
            args = popen.call_args.args[0]
            self.assertIn("--offline", args)
            self.assertNotIn("--image", args)
            self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.PIPE)
            process.communicate.assert_called_once_with(input="Categorize this charge\n/exit\n", timeout=0.25)

    def test_cancelled_scan_preserves_completed_receipts_but_not_partial_ones(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            photos = [str(root / name) for name in ("completed.png", "interrupted.png")]
            for photo in photos:
                Image.new("RGB", (200, 320), "white").save(photo)
            saved = []

            with patch("local_receipts.local_reader") as reader:
                reader.return_value.side_effect = [_RECEIPT, LocalScanCancelled()]
                results = analyze_receipts_locally(
                    photos, root, on_status=lambda _: None, cancel_check=lambda: False, on_each=saved.append,
                )
            self.assertEqual([row["source_file"] for row in results], photos[:1])
            self.assertEqual(saved, results)

    def test_cancellation_reaps_the_running_model_process(self):
        spawned = []
        launched = threading.Event()
        cancelled = threading.Event()
        popen = subprocess.Popen

        def launch(_args, **kwargs):
            process = popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
            spawned.append(process)
            launched.set()
            return process

        with tempfile.TemporaryDirectory() as temp, patch("local_qwen._exe", return_value=Path(temp) / "qwen"), patch(
            "local_qwen.subprocess.Popen", side_effect=launch,
        ), ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(_read_image, Path(temp), Path(temp) / "receipt.jpg", cancelled.is_set)
            try:
                self.assertTrue(launched.wait(5))
                self.assertIsNone(spawned[0].poll())
            finally:
                cancelled.set()
            with self.assertRaises(LocalScanCancelled):
                result.result(timeout=5)
            self.assertIsNotNone(spawned[0].returncode)
            self.assertIsNotNone(spawned[0].poll())

    def test_cancelled_install_removes_staged_download_and_preserves_previous_model(self):
        cancelled = threading.Event()
        valid = b"synthetic model weights"
        asset = _Asset("https://example.test/model.gguf", len(valid), hashlib.sha256(valid).hexdigest())

        class CancelledDownload(httpx.SyncByteStream):
            def __iter__(self):
                yield valid[:4]
                cancelled.set()
                yield valid[4:]

        client = httpx.Client(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, stream=CancelledDownload())
        ))
        with tempfile.TemporaryDirectory() as temp, patch("local_qwen._WEIGHTS", (asset,)), patch(
            "local_qwen._runtime_asset", return_value=asset,
        ), patch("local_qwen.httpx.Client", return_value=client), patch("local_qwen._read_image") as read:
            root = Path(temp)
            folder = root / "local-models" / "previous"
            folder.mkdir(parents=True)
            old = folder / asset.filename
            old.write_bytes(b"previous model")
            with patch("local_qwen._pack_dir", return_value=folder), self.assertRaises(LocalScanCancelled):
                install_local_qwen(root, cancel_check=cancelled.is_set)
            self.assertEqual(old.read_bytes(), b"previous model")
            self.assertEqual(list(folder.parent.iterdir()), [folder])
            read.assert_not_called()

    def test_download_verifies_checksum_and_archive_cannot_write_outside_runtime(self):
        valid = b"synthetic model weights"
        asset = _Asset("https://example.test/model.gguf", len(valid), hashlib.sha256(valid).hexdigest())
        with tempfile.TemporaryDirectory() as temp, httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"x" * len(valid))),
        ) as client:
            root = Path(temp)
            with self.assertRaisesRegex(RuntimeError, "integrity check"):
                _download(client, asset, root / "model.gguf")
            archive = root / "runtime.zip"
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr("../llama-mtmd-cli.exe", b"untrusted test")
            with self.assertRaisesRegex(RuntimeError, "Invalid path"):
                _unpack_runtime(archive, root / "runtime")
            self.assertFalse((root / "llama-mtmd-cli.exe").exists())
