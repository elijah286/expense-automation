import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from browser_automation import analyze_receipts_with_llm
from expense_lines_cache import load_receipt_line_matches, save_expense_lines_cache
from receipt_ai import request_claude_json, request_gemini_json
from web.service import ExpenseService


def _gemini_response(result):
    return httpx.Response(200, json={"candidates": [{
        "finishReason": "STOP",
        "content": {"parts": [
            {"thought": True, "text": "Internal thought"},
            {"text": json.dumps(result)},
        ]},
    }]})


def _claude_response(result):
    return httpx.Response(200, json={"stop_reason": "end_turn", "content": [
        {"type": "thinking", "thinking": "Internal thought"},
        {"type": "text", "text": json.dumps(result)},
    ]})


class ReceiptProviderTests(unittest.TestCase):
    def test_selected_provider_scans_images_and_pdfs_and_matches_transactions(self):
        for provider in ("gemini", "claude"):
            with self.subTest(provider=provider):
                self._exercise_provider(provider)

    def _exercise_provider(self, provider):
        with tempfile.TemporaryDirectory() as temp:
            app_dir = Path(temp)
            image = app_dir / "receipt.jpg"
            pdf = app_dir / "receipt.pdf"
            image.write_bytes(b"synthetic-image")
            pdf.write_bytes(b"%PDF-synthetic")
            (app_dir / "state.json").write_text(json.dumps({"receipt_paths": [str(image), str(pdf)]}))
            (app_dir / "settings.json").write_text(json.dumps({"receipt_ai_provider": provider}))
            save_expense_lines_cache(app_dir, [{
                "line_id": "line-1", "merchant_name": "Billing Alias", "amount": "18.50",
                "currency": "USD", "transaction_date": "2026-03-10",
            }])
            documents = []
            match_requests = []

            def handle(request):
                self.assertFalse(request.url.query)
                payload = json.loads(request.content)
                if provider == "gemini":
                    self.assertEqual(request.url.host, "generativelanguage.googleapis.com")
                    self.assertEqual(request.url.path, "/v1beta/models/gemini-4-hydrogen:generateContent")
                    self.assertEqual(request.headers["x-goog-api-key"], "synthetic-gemini-key")
                    self.assertEqual(payload["generationConfig"]["responseMimeType"], "application/json")
                    parts = payload["contents"][0]["parts"]
                    reply = _gemini_response
                    text = parts[0]["text"]
                else:
                    self.assertEqual(request.url.host, "api.anthropic.com")
                    self.assertEqual(request.url.path, "/v1/messages")
                    self.assertEqual(request.headers["x-api-key"], "synthetic-claude-key")
                    self.assertEqual(request.headers["anthropic-version"], "2023-06-01")
                    self.assertEqual(payload["model"], "claude-haiku-5-5")
                    parts = payload["messages"][0]["content"]
                    reply = _claude_response
                    self.assertEqual(parts[-1]["type"], "text")
                    text = parts[-1]["text"]
                if len(parts) == 2:
                    if provider == "gemini":
                        obj = parts[1]["inlineData"]
                        mime_type = obj["mimeType"]
                    else:
                        obj = parts[0]["source"]
                        mime_type = obj["media_type"]
                        self.assertEqual(obj["type"], "base64")
                        self.assertEqual(parts[0]["type"], "document" if mime_type == "application/pdf" else "image")
                    documents.append((mime_type, base64.b64decode(obj["data"])))
                    is_pdf = mime_type == "application/pdf"
                    return reply({
                        "vendor": "River Cafe", "total_amount": 18.50 if is_pdf else 9.00,
                        "receipt_date": "2026-03-10", "currency": "USD",
                    })
                match_requests.append(text)
                return reply({
                    "best_receipt": str(pdf), "confidence": 0.9, "reason": "River Cafe receipt.pdf",
                })

            service = ExpenseService(app_dir)
            with httpx.Client(transport=httpx.MockTransport(handle)) as client, patch(
                "receipt_ai.httpx.post", client.post,
            ), patch(
                f"keychain_credentials.get_keychain_{provider}_key", return_value=f"synthetic-{provider}-key",
            ), patch.object(
                service, "_get_openai_key", side_effect=AssertionError("Selected provider must not use the OpenAI key"),
            ), patch(
                "browser_automation.build_openai_client", side_effect=AssertionError("Unexpected OpenAI scan"),
            ), patch(
                "receipt_matching.build_openai_client", side_effect=AssertionError("Unexpected OpenAI match"),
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

    def test_claude_rejects_unsupported_documents_before_sending(self):
        with patch("receipt_ai.httpx.post") as post:
            with self.assertRaisesRegex(RuntimeError, "Convert it to JPEG, PNG, or PDF"):
                request_claude_json(
                    api_key="synthetic-key", model="claude-test", prompt="Receipt",
                    inline_document=("image/heic", "synthetic-data"),
                )
        post.assert_not_called()

    def test_claude_access_errors_and_incomplete_responses_do_not_expose_payloads(self):
        for response, message in (
            (httpx.Response(401, text="synthetic-secret"), "Check your API key in Settings"),
            (httpx.Response(200, json={"stop_reason": "max_tokens", "content": [
                {"type": "text", "text": "synthetic-secret"},
            ]}), "stopped before completing the response"),
        ):
            with self.subTest(message=message), patch("receipt_ai.httpx.post", return_value=response):
                with self.assertRaisesRegex(RuntimeError, message) as caught:
                    request_claude_json(api_key="synthetic-secret", model="claude-test", prompt="Receipt")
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
