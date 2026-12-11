import hashlib
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx
import pymupdf
from PIL import Image

from expense_lines_cache import load_analyses_snapshot, load_receipt_line_matches, save_expense_lines_cache
from local_qwen import LOCAL_MODEL_NAME, LocalScanCancelled, _Asset, _download, _unpack_runtime
from local_receipts import _merge_pages, analyze_receipts_locally
from web.service import ExpenseService


_RECEIPT = {
    "vendor": "Sample Cafe", "receipt_date": "March 19, 2026",
    "total_amount": 18.50, "currency": "USD",
    "card_charged_amount": None, "card_charged_currency": None,
}


class LocalReceiptTests(unittest.TestCase):
    def test_conflicting_pages_leave_total_blank_for_review(self):
        merged = _merge_pages([_RECEIPT, {**_RECEIPT, "total_amount": 25.50}])
        self.assertEqual(merged["receipt_date"], "2026-03-19")
        self.assertIsNone(merged["total_amount"])
        self.assertEqual(merged["currency"], "")
        self.assertIn("verify", merged["notes"])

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
            "receipt_matching.match_one_expense_line_to_receipts",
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
            self.assertNotIn("unmatched", matches)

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

    def test_cancelled_scan_does_not_save_a_partial_page(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            photo = root / "synthetic.png"
            Image.new("RGB", (200, 320), "white").save(photo)

            def read(picture, cancelled):
                raise LocalScanCancelled()

            with patch("local_receipts.local_reader", return_value=read):
                self.assertEqual(analyze_receipts_locally(
                    [str(photo)], root, on_status=lambda _: None, cancel_check=lambda: False,
                    on_each=lambda _: self.fail("Incomplete receipt was saved"),
                ), [])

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
