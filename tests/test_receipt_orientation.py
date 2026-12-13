"""Synthetic receipts exercise the same scan boundaries for both providers."""
import base64
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

import browser_automation as cloud
import local_receipts as local
from matching.receipt_dates import printed_purchase_date, read_printed_date
from receipt_ai import ReceiptAIConfig
from receipt_ocr_check import check_orientation
from receipt_orientation import MODEL, photo_turns, rotate
from web.activity_log import ActivityLog
from web.service import ExpenseService


class PhotoTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "café receipt.jpg"
        self.page = Image.new("RGB", (320, 720), "white")
        ImageDraw.Draw(self.page).rectangle((0, 0, 150, 68), fill="black")
        rotate(self.page, 3).save(self.path)

    @unittest.skipUnless(MODEL.exists(), "Run packaging/prepare_receipt_ocr.py to install offline data")
    def test_real_network_all_four_directions_and_city_data_offline(self):
        with patch("socket.socket.connect", side_effect=AssertionError("Network access")):
            check_orientation()
            self.assertEqual(photo_turns(self._blank()), 0)

    def _blank(self):
        path = self.root / "empty.png"
        Image.new("RGB", (400, 400), "white").save(path)
        return path

    def test_exif_first_and_invalidate_on_replace(self):
        with patch("receipt_orientation.document_turns", return_value=0) as classifier:
            photo_turns(self.path)
            photo_turns(self.path)
            classifier.assert_called_once()
            self.assertEqual(classifier.call_args.args[0].size, (720, 320))
            exif = Image.Exif()
            exif[274] = 6
            rotate(self.page, 3).save(self.path, exif=exif)
            self.assertEqual(photo_turns(self.path), 0)
            self.assertEqual(classifier.call_count, 2)
            self.assertEqual(classifier.call_args.args[0].size, self.page.size)

    def test_same_pixels_before_provider_and_ocr_and_live_preview_then_reload(self):
        service = ExpenseService(self.root)
        source = str(self.path)
        original = self.path.read_bytes()
        (self.root / "state.json").write_text(json.dumps({"receipt_paths": [source]}))
        fields = {"vendor": "Market", "total_amount": 8, "currency": "EUR"}
        calls = []

        def check(picture):
            self.assertEqual(service.get_receipt_by_path(source).rotation, 1)
            with Image.open(picture) as image:
                self.assertEqual(image.size, self.page.size)
                self.assertLess(image.getpixel((32, 32))[0], 40)
                self.assertNotIn(274, image.getexif())

        def read_local(picture, _cancel):
            calls.append("local")
            check(picture)
            return {**fields, "receipt_date": "2025-03-19"}

        def read_cloud(**kwargs):
            calls.append("cloud")
            uri = kwargs["input"][0]["content"][1]["image_url"]
            check(BytesIO(base64.b64decode(uri.split(",")[1])))
            return type("Reply", (), {"output_text": json.dumps({
                **fields, "printed_date": "2025-03-19", "display_rotation_quarter_turns": 3,
            })})

        def read_text(picture):
            calls.append("ocr")
            check(picture)
            return "Purchase date: 2025-03-19"

        with (
            patch("web.activity_log.activity_log", ActivityLog()),
            patch("receipt_orientation.document_turns", return_value=1) as detect,
            patch("local_receipts.local_reader", return_value=read_local),
            patch("local_receipts.supports_purchase_date_recovery", return_value=True),
            patch("local_receipts._use_tesseract", return_value=False),
            patch("local_receipts._photo_text_on_macos", side_effect=read_text),
            patch("browser_automation.build_openai_client") as provider,
        ):
            provider.return_value.responses.create.side_effect = read_cloud
            for ai in (ReceiptAIConfig("local", "", mode="local"), ReceiptAIConfig("model", "test")):
                result, = service._scan_receipt_files([source], ai, lambda _: None)
                self.assertEqual(result["display_rotation_quarter_turns"], 1)
                self.assertEqual(result["receipt_date"], "2025-03-19")
            detect.assert_called_once()
        self.assertEqual(calls, ["local", "ocr", "cloud", "ocr"])
        self.assertEqual(self.path.read_bytes(), original)
        from expense_lines_cache import save_analyses_snapshot
        save_analyses_snapshot(self.root, [result])
        self.assertEqual(ExpenseService(self.root).get_receipt_by_path(source).rotation, 1)


class EvidenceTests(unittest.TestCase):
    def test_register_labels_survive_split_rows_and_bad_clocks(self):
        for stamp in ("Ordered: 3/4/25 9:3T XM", "Ordered:\n3/4/25\n9:37 AM",
                      "03/04/2325 09:42 PM\n---- Check Closed ----\n03/04/2025 09:44 PM",
                      "CheckClosed: 03/04/2025 09:44 PM", "Trans Date: 03/04/2025 09 44 PM"):
            with self.subTest(stamp=stamp):
                self.assertEqual(printed_purchase_date(stamp, allow_timestamp=True, seller_territory="US"), "2025-03-04")
                self.assertEqual(printed_purchase_date(stamp, allow_timestamp=True, seller_territory="GB"), "2025-04-03")
                self.assertFalse(printed_purchase_date(stamp, allow_timestamp=True))
        self.assertEqual(read_printed_date("28 02. 2025 - 19:24:30"), "2025-02-28")

    def test_overnight_check_and_conflicting_payments(self):
        stamp = "Ordered: 2025-03-01 23:30\nCheck Closed\n2025-03-02 00:05"
        self.assertEqual(printed_purchase_date(stamp, allow_timestamp=True), "2025-03-02")
        self.assertEqual(printed_purchase_date(stamp + "\nCheck Closed: 2025-03-03 08:40", allow_timestamp=True), "")
        self.assertFalse(printed_purchase_date("Print date: 2025-03-01 08:00", allow_timestamp=True))

    def test_wrong_transcription_cannot_block_a_verified_check(self):
        for unit, address, expected in (
            ("$", "NY STATE TAX", ("2025-04-03", "USD")),
            ("$", "C.P. 23010\nCafeteria S.A. de C.V.", ("2025-03-04", "MXN")),
        ):
            fields = {"vendor": "Cafe", "total_amount": 12, "currency": unit, "printed_date": "04/30/21"}
            cloud._normalize_receipt_currency_root(fields)
            fields["receipt_date"] = read_printed_date(fields["printed_date"])
            local._with_printed_facts(Path("a.jpg"), fields, address + "\nOrdered: 04/03/25 7:5T PM", self.fail)
            self.assertEqual((fields["receipt_date"], fields["currency"]), expected)
            self.assertTrue(fields["currency_inferred"])

    def test_footer_is_not_a_print_date_but_a_real_expiry_stays_excluded(self):
        for text, expected in (
            ("Print name below. The amount will be billed at checkout.", "2025-04-03"),
            ("Print date: 04/03/25", ""), ("Expires: 04/03/25", ""),
        ):
            data = dict(vendor="Cafe", receipt_date="", printed_date="04/03/25 06:15 AM", total_amount=12)
            local._with_printed_facts(Path("photo.jpg"), data, "Country: US\n" + text, lambda _: None)
            self.assertEqual(data["receipt_date"], expected)
            if expected:
                self.assertEqual(data["date_source"], "transcription_unverified")

    def test_tax_letters_and_currency_conflicts(self):
        for marker, text, expected in (
            ("C", "TVA: BE0123.456.789\nTotal 17.00", "EUR"),
            ("MC", "Country: Canada\nTotal 17.00", "CAD"),
            ("$", "Country: France\nTotal $17.00", ""),
            ("$", "Country: Mexico\nExchange rate USD 0.05", ""),
            ("$", "Bill to:\nNY STATE TAX", ""),
            ("kr", "Country: US", ""),
        ):
            with self.subTest(marker=marker, text=text):
                data = {"vendor": "Cafe", "total_amount": 17, "currency": marker}
                cloud_data = {**data, "receipt_date": ""}
                cloud._normalize_receipt_currency_root(cloud_data)
                for result in (cloud_data, local._merge_pages([data])):
                    local._with_printed_facts(Path("a.jpg"), result, text, lambda _: None)
                    self.assertEqual(result["currency"], expected)

    def test_combined_city_region_needs_support_and_stays_inferred(self):
        for location, expected in (("Market City, NY", "USD"), ("Market City, ON", "CAD"),
                                   ("Market City, WA", ""), ("Market City", "")):
            result = dict(vendor="Cafe", currency_symbol="$", merchant_location={"city": location},
                          printed_date="02/21/25", receipt_date="2025-02-21", total_amount=12)
            local._with_printed_facts(Path("a.jpg"), result, "Check Closed\n02/21/25 6:42 AM", self.fail)
            self.assertEqual(result["currency"], expected)
            self.assertEqual(bool(result.get("currency_inferred")), bool(expected))

    def test_blur_recovery_requires_two_legible_matching_days(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "photo.jpg"
            photo = Image.new("RGB", (880, 1530), "white")
            photo.save(path)
            for stamp, expected in (("2025-02-11", "2025-02-11"), ("2025-02-14", ""), ("unreadable", "")):
                data = dict(receipt_date="2025-02-19", printed_date="02/19/25", total_amount=12, vendor="Cafe")
                with (
                    patch("local_receipts.photo_taken_date", return_value="2025-02-11"),
                    patch("local_receipts.supports_purchase_date_recovery", return_value=True),
                    patch("local_receipts.sharpened_bands", return_value=iter([photo, photo])),
                    patch("local_receipts._recognize_photo", side_effect=["2025-02-11 10:23", stamp + " 10:21"]),
                ):
                    local._with_printed_facts(
                        path, data, "Country: US\n20/50/2025", lambda _: None, date_reader=lambda *_: (None, None),
                    )
                self.assertEqual(data["receipt_date"], expected)
                self.assertEqual(bool(data.get("date_from_enhanced_ocr")), bool(expected))

    def test_focused_reread_requires_printed_agreement_and_never_promotes_camera_time(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "photo.jpg"
            Image.new("RGB", (880, 1530), "white").save(path)
            for second, expected in (("04/20/25 8:27", "2025-04-20"), ("04/21/25 8:27", ""), (None, "")):
                def read(views, prompt):
                    self.assertEqual(len(views), 2)
                    self.assertNotIn("2025-04-20", prompt)
                    self.assertNotIn("2022", prompt)
                    return "04/20/25 8:26", second

                data = dict(receipt_date="2022-04-28", printed_date="04/28/22", total_amount=12, vendor="Cafe")
                with patch("local_receipts.photo_taken_date", return_value="2025-04-20"):
                    local._with_printed_facts(path, data, "Country: US\nTotal $12.00", lambda _: None, date_reader=read)
                self.assertEqual(data["receipt_date"], expected)
                if expected:
                    self.assertEqual(data["date_source"], "transcription_unverified")
                else:
                    self.assertEqual(data["photo_taken_date"], "2025-04-20")
