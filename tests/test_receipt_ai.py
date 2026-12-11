import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from browser_automation import analyze_receipts_with_llm
from expense_lines_cache import load_receipt_line_matches, save_expense_lines_cache
from receipt_ai import request_gemini_json
from web.service import ExpenseService


def _gemini_response(result):
    return httpx.Response(200, json={"candidates": [{
        "finishReason": "STOP",
        "content": {"parts": [
            {"thought": True, "text": "Internal thought"},
            {"text": json.dumps(result)},
        ]},
    }]})


class GeminiReceiptTests(unittest.TestCase):
    def test_selected_provider_scans_images_and_pdfs_and_matches_transactions(self):
        with tempfile.TemporaryDirectory() as temp:
            app_dir = Path(temp)
            image = app_dir / "receipt.jpg"
            pdf = app_dir / "receipt.pdf"
            image.write_bytes(b"synthetic-image")
            pdf.write_bytes(b"%PDF-synthetic")
            (app_dir / "state.json").write_text(json.dumps({"receipt_paths": [str(image), str(pdf)]}))
            (app_dir / "settings.json").write_text('{"receipt_ai_provider": "gemini"}')
            save_expense_lines_cache(app_dir, [{
                "line_id": "line-1", "merchant_name": "Billing Alias", "amount": "18.50",
                "currency": "USD", "transaction_date": "2026-03-10",
            }])
            documents = []
            match_requests = []

            def handle(request):
                self.assertEqual(request.url.host, "generativelanguage.googleapis.com")
                self.assertEqual(request.url.path, "/v1beta/models/gemini-4-hydrogen:generateContent")
                self.assertEqual(request.headers["x-goog-api-key"], "synthetic-gemini-key")
                self.assertFalse(request.url.query)
                payload = json.loads(request.content)
                self.assertEqual(payload["generationConfig"]["responseMimeType"], "application/json")
                parts = payload["contents"][0]["parts"]
                if len(parts) == 2:
                    obj = parts[1]["inlineData"]
                    documents.append((obj["mimeType"], base64.b64decode(obj["data"])))
                    is_pdf = obj["mimeType"] == "application/pdf"
                    return _gemini_response({
                        "vendor": "River Cafe", "total_amount": 18.50 if is_pdf else 9.00,
                        "receipt_date": "2026-03-10", "currency": "USD",
                    })
                match_requests.append(parts[0]["text"])
                return _gemini_response({
                    "best_receipt": str(pdf), "confidence": 0.9, "reason": "River Cafe receipt.pdf",
                })

            service = ExpenseService(app_dir)
            with httpx.Client(transport=httpx.MockTransport(handle)) as client, patch(
                "receipt_ai.httpx.post", client.post,
            ), patch(
                "keychain_credentials.get_keychain_gemini_key", return_value="synthetic-gemini-key",
            ), patch.object(
                service, "_get_openai_key", side_effect=AssertionError("Gemini must not use the OpenAI key"),
            ):
                self.assertEqual(service.analyze_receipts(), {"analyzed": 2})
                self.assertEqual(service.rescan_receipts([str(pdf)]), {"rescanned": 1})
                summary = service.run_full_matching_pipeline()
                self.assertEqual(summary, {"deterministic_updated": 0, "llm_updated": 1, "total": 1})
                self.assertEqual(load_receipt_line_matches(app_dir)["line-1"]["best_receipt"], str(pdf))
                summary = service.rescan_lines_for_match(["line-1"])
                self.assertEqual(summary, {"deterministic_updated": 0, "llm_updated": 1})

            self.assertEqual(documents, [
                ("image/jpeg", b"synthetic-image"),
                ("application/pdf", b"%PDF-synthetic"),
                ("application/pdf", b"%PDF-synthetic"),
            ])
            self.assertEqual(len(match_requests), 2)
            for prompt in match_requests:
                self.assertIn(str(pdf), prompt)
                self.assertIn("Billing Alias", prompt)

    def test_gemini_access_error_does_not_echo_provider_payload(self):
        with patch("receipt_ai.httpx.post", return_value=httpx.Response(403, text="synthetic-secret")):
            with self.assertRaisesRegex(RuntimeError, "Check your API key in Settings") as caught:
                request_gemini_json(api_key="synthetic-secret", model="gemini-test", prompt="Receipt")
        self.assertNotIn("synthetic-secret", str(caught.exception))

    def test_existing_openai_pdf_scan_still_uploads_and_cleans_up(self):
        client = Mock()
        client.files.create.return_value.id = "synthetic-pdf-id"
        client.responses.create.return_value.output_text = '{"vendor": "River Cafe", "total_amount": 18.5}'
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.build_openai_client", return_value=client,
        ) as build, patch("receipt_ai.httpx.post", side_effect=AssertionError("Unexpected Gemini request")):
            pdf = Path(temp) / "receipt.pdf"
            pdf.write_bytes(b"%PDF-synthetic")
            receipt, = analyze_receipts_with_llm([str(pdf)], "openai-test", "openai-key")
            self.assertEqual(receipt["source_file"], str(pdf))
            self.assertEqual(receipt["vendor"], "River Cafe")
            build.assert_called_once_with("openai-key", http_verify_preferred=None)
            client.files.create.assert_called_once_with(
                file=("receipt.pdf", b"%PDF-synthetic", "application/pdf"), purpose="user_data",
            )
            parts = client.responses.create.call_args.kwargs["input"][0]["content"]
            self.assertIn({"type": "input_file", "file_id": "synthetic-pdf-id"}, parts)
            client.files.delete.assert_called_once_with("synthetic-pdf-id")
