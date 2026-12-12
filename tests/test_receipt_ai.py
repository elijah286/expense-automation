import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import ExifTags, Image

from browser_automation import analyze_receipts_with_llm
from expense_lines_cache import load_analyses_snapshot, load_receipt_state, save_analyses_snapshot
from persistence.atomic_json import atomic_write_json
from receipt_ai import ReceiptAIConfig
from web.activity_log import ActivityLog
from web.service import ExpenseService


class OpenAIReceiptTests(unittest.TestCase):
    def test_scan_reads_photo_date_locally_and_keeps_printed_seller_place(self):
        client = Mock()
        client.responses.create.return_value.output_text = json.dumps({
            "vendor": "Sample Shop", "receipt_date": None, "total_amount": 3.99, "currency": "USD",
            "merchant_city": "Riverton", "merchant_venue": "Riverton Airport Terminal 2",
            "photo_taken_date": "2020-01-01", "merchant_location": {"latitude": "40.1234"},
        })
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ):
            photo = Path(temp) / "receipt.jpg"
            exif = Image.Exif()
            exif[ExifTags.Base.DateTimeOriginal] = "2026:04:21 17:05:12"
            Image.new("RGB", (100, 150), "white").save(photo, exif=exif)
            receipt, = analyze_receipts_with_llm([str(photo)], "gpt-4.1-mini", "test-key")
        self.assertIsNone(receipt["receipt_date"])
        self.assertIsNone(receipt["transaction_date"])
        self.assertEqual(receipt["photo_taken_date"], "2026-04-21")
        self.assertEqual(receipt["merchant_location"], {"city": "Riverton", "venue": "Riverton Airport Terminal 2"})

    def test_scans_images_and_pdfs_with_openai_and_cleans_up_upload(self):
        client = Mock()
        client.files.create.return_value.id = "synthetic-pdf-id"
        log = ActivityLog()
        log.set_active_task("Receipt Analysis")
        progress_at_read = []
        processing_at_read = []
        messages = []
        receipts = iter((
            {"vendor": "River Cafe", "receipt_date": "2026-03-19", "total_amount": 18.5, "currency": "EUR"},
            {"vendor": None, "total_amount": 0},
        ))

        def read_receipt(**_):
            state = log.get_state()
            progress_at_read.append(state["progress"])
            processing_at_read.append(log.get_receipt_scans())
            return Mock(output_text=json.dumps(next(receipts)))

        client.responses.create.side_effect = read_receipt
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ) as build, patch("web.activity_log.activity_log", log):
            app_dir = Path(temp)
            image = app_dir / "receipt.jpg"
            pdf = app_dir / "receipt.pdf"
            image.write_bytes(b"synthetic-image")
            pdf.write_bytes(b"%PDF-synthetic")
            (app_dir / "state.json").write_text(json.dumps({
                "receipt_paths": [str(image), str(app_dir / "missing.pdf"), str(pdf)],
            }))
            (app_dir / "settings.json").write_text('{"receipt_ai_provider": "claude"}')
            service = ExpenseService(app_dir)
            with patch.object(service, "_get_openai_key", return_value="openai-key"):
                result = service.analyze_receipts(on_status=messages.append)

            self.assertEqual(result["analyzed"], 2)
            self.assertEqual(result["unavailable_receipt_count"], 1)
            self.assertEqual(progress_at_read, [0.0, 0.5])
            self.assertEqual(processing_at_read, [
                {str(image): "scanning", str(pdf): "queued"}, {str(pdf): "scanning"},
            ])
            self.assertEqual(log.get_receipt_scans(), {})
            self.assertEqual(log.get_state()["progress"], 1.0)
            self.assertIn(
                "Scanned receipt.jpg: Merchant: River Cafe; Purchase date: 2026-03-19; Total: 18.50 EUR",
                messages,
            )
            self.assertIn(
                "REVIEW REQUIRED: Scanned receipt.pdf: Total: 0.00; Not found: merchant, purchase date, currency",
                messages,
            )
            self.assertEqual(
                messages[-1], "Receipt scan results: 2/2 scanned; 1 with all key fields; 1 missing key fields.",
            )
            build.assert_called_once_with("openai-key", http_verify_preferred=None)
            client.files.create.assert_called_once_with(
                file=("receipt.pdf", b"%PDF-synthetic", "application/pdf"), purpose="user_data",
            )
            image_request, pdf_request = client.responses.create.call_args_list
            image_content = image_request.kwargs["input"][0]["content"][1]
            self.assertEqual(image_content["type"], "input_image")
            self.assertEqual(base64.b64decode(image_content["image_url"].split(",", 1)[1]), b"synthetic-image")
            self.assertIn(
                {"type": "input_file", "file_id": "synthetic-pdf-id"}, pdf_request.kwargs["input"][0]["content"],
            )
            client.files.delete.assert_called_once_with("synthetic-pdf-id")

    def test_rescan_saves_a_completed_receipt_before_a_later_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paths = [root / name for name in ("completed.jpg", "failed.jpg")]
            for path in paths:
                path.touch()
            sources = [str(path) for path in paths]
            save_analyses_snapshot(root, [{"source_file": source, "vendor": "Old Vendor"} for source in sources])
            service = ExpenseService(root)

            def interrupted_scan(paths, _model, _key, *, on_start, on_each, **_kwargs):
                on_start(paths[0])
                on_each({"source_file": paths[0], "vendor": "New Vendor"})
                on_start(paths[1])
                raise RuntimeError("Synthetic provider error")

            with patch("browser_automation.analyze_receipts_with_llm", side_effect=interrupted_scan):
                result = service.rescan_receipts(sources, ai=ReceiptAIConfig("synthetic", "test-key"))
            self.assertEqual(result, {"error": "Synthetic provider error"})
            receipts = {receipt.filename: receipt for receipt in ExpenseService(root).get_receipts()}
            self.assertEqual(receipts["completed.jpg"].vendor, "New Vendor")
            self.assertFalse(receipts["completed.jpg"].rescan_pending)
            self.assertEqual(receipts["failed.jpg"].vendor, "Old Vendor")
            self.assertTrue(receipts["failed.jpg"].rescan_pending)

    def test_removal_discards_saved_and_in_flight_scan_data_before_reimport(self):
        for rescan in (False, True):
            with self.subTest(rescan=rescan), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                service = ExpenseService(root)
                old = service.import_uploaded_content("same-name.jpg", b"receipt")
                analysis = {"source_file": old, "vendor": "Stale Vendor"}
                state = load_receipt_state(root)
                state["analyses"] = [analysis]
                atomic_write_json(root / "state.json", state)
                if rescan:
                    save_analyses_snapshot(root, [analysis])

                def finish(paths, _model, _key, *, on_each, **_kwargs):
                    self.assertEqual(paths, [old])
                    self.assertEqual(service.remove_receipts(paths), 1)
                    self.assertTrue(Path(old).is_file())
                    Path(old).unlink()
                    fresh = service.import_uploaded_content("same-name.jpg", b"receipt")
                    self.assertNotEqual(fresh, old)
                    on_each(analysis)
                    return [analysis]

                with patch("browser_automation.analyze_receipts_with_llm", side_effect=finish):
                    ai = ReceiptAIConfig("synthetic", "test-key")
                    result = service.rescan_receipts([old], ai=ai) if rescan else service.analyze_receipts(ai=ai)
                self.assertEqual(result, {"rescanned" if rescan else "analyzed": 0})
                self.assertEqual(load_analyses_snapshot(root), [])
                self.assertEqual(load_receipt_state(root)["analyses"], [])
                document, = ExpenseService(root).get_receipts()
                self.assertFalse(document.analyzed)
                self.assertFalse(document.raw_analysis)

    def test_scan_records_printed_evidence_without_guessed_exchange_rates(self):
        client = Mock()
        client.responses.create.return_value.output_text = json.dumps({
            "vendor": "Travel Example",
            "receipt_date": None,
            "printed_date": "03/04/26",
            "currency": "EUR",
            "total_amount": 31.25,
            "payable_total_label": "Paid",
            "card_charged_amount": 35.30,
            "card_charged_currency": "USD",
            "card_charge_label": "Actual card charge",
            "purchase_facts": ["  Munich ", "2 room nights", "Munich"],
            "estimated_usd_total": 60,
            "line_items": [{"amount": 31.25, "description": "Fare", "estimated_usd": 60}],
        })
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ):
            image = Path(temp) / "receipt.jpg"
            image.write_bytes(b"synthetic-image")
            receipt, = analyze_receipts_with_llm([str(image)], "gpt-4.1-mini", "test-key")

            self.assertEqual(receipt["printed_date"], "03/04/26")
            self.assertIsNone(receipt["receipt_date"])
            self.assertEqual(receipt["matched_amount"], 31.25)
            self.assertEqual(receipt["payable_total_label"], "Paid")
            self.assertEqual(receipt["card_charged_amount"], 35.30)
            self.assertEqual(receipt["purchase_facts"], ["Munich", "2 room nights"])
            self.assertNotIn("estimated_usd_total", receipt)
            self.assertNotIn("estimated_usd", receipt["line_items"][0])
            self.assertTrue(client.responses.create.call_args.kwargs["text"]["format"]["strict"])

            client.responses.create.return_value.output_text = "not valid JSON"
            with self.assertRaisesRegex(RuntimeError, "valid receipt JSON"):
                analyze_receipts_with_llm([str(image)], "gpt-4.1-mini", "test-key")
