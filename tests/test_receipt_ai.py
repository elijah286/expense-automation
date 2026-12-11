import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from browser_automation import analyze_receipts_with_llm
from web.service import ExpenseService


class OpenAIReceiptTests(unittest.TestCase):
    def test_scans_images_and_pdfs_with_openai_and_cleans_up_upload(self):
        client = Mock()
        client.files.create.return_value.id = "synthetic-pdf-id"
        client.responses.create.return_value.output_text = '{"vendor": "River Cafe", "total_amount": 18.5}'
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ) as build:
            app_dir = Path(temp)
            image = app_dir / "receipt.jpg"
            pdf = app_dir / "receipt.pdf"
            image.write_bytes(b"synthetic-image")
            pdf.write_bytes(b"%PDF-synthetic")
            (app_dir / "state.json").write_text(json.dumps({"receipt_paths": [str(image), str(pdf)]}))
            (app_dir / "settings.json").write_text('{"receipt_ai_provider": "claude"}')
            service = ExpenseService(app_dir)
            with patch.object(service, "_get_openai_key", return_value="openai-key"):
                self.assertEqual(service.analyze_receipts(), {"analyzed": 2})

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
            self.assertNotIn("estimated_usd_total", receipt)
            self.assertNotIn("estimated_usd", receipt["line_items"][0])
            self.assertTrue(client.responses.create.call_args.kwargs["text"]["format"]["strict"])

            client.responses.create.return_value.output_text = "not valid JSON"
            with self.assertRaisesRegex(RuntimeError, "valid receipt JSON"):
                analyze_receipts_with_llm([str(image)], "gpt-4.1-mini", "test-key")
