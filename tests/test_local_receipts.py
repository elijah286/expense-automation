import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pymupdf
from PIL import Image

from expense_lines_cache import load_analyses_snapshot, load_receipt_line_matches, save_expense_lines_cache
from local_ocr import _Weight, install_local_ocr, local_ocr_installed
from local_receipts import extract_receipt_fields
from web.service import ExpenseService


class LocalReceiptTests(unittest.TestCase):
    def test_prefers_paid_total_and_preserves_a_separately_printed_card_charge(self):
        result = extract_receipt_fields([
            "Facture", "Bistro des Lilas", "Date: 25.09.26", "Sous-total 950,00 EUR",
            "Total TTC 1.234,56 EUR", "Actual card charge USD 1350.29", "Balance due 0,00 EUR",
        ])
        self.assertEqual(
            (result["vendor"], result["receipt_date"], result["total_amount"], result["currency"]),
            ("Bistro des Lilas", "2026-09-25", 1234.56, "EUR"),
        )
        self.assertEqual((result["card_charged_amount"], result["card_charged_currency"]), (1350.29, "USD"))

    def test_leaves_conflicting_totals_ambiguous_dates_and_unqualified_dollar_blank(self):
        result = extract_receipt_fields([
            "Example Market", "Date: 03/04/26", "Grand total $18.50", "Grand total $25.50",
        ])
        self.assertIsNone(result["total_amount"])
        self.assertEqual(result["receipt_date"], "")
        self.assertEqual(result["currency"], "")
        self.assertIn("verify", result["notes"])

    def test_searchable_pdf_and_matching_need_neither_pack_nor_openai_key(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"OPENAI_API_KEY": ""}), patch(
            "keychain_credentials.get_keychain_openai_key", return_value="",
        ), patch("keychain_credentials.get_oracle_credentials", return_value={}), patch(
            "browser_automation.analyze_receipts_with_llm",
            side_effect=AssertionError("On-device must not upload a receipt"),
        ), patch(
            "receipt_matching.match_one_expense_line_to_receipts",
            side_effect=AssertionError("On-device must not send transaction data"),
        ), patch("local_receipts.load_local_ocr", side_effect=AssertionError("No OCR needed for searchable PDF")):
            root = Path(temp)
            source = root / "synthetic.pdf"
            with pymupdf.open() as document:
                page = document.new_page()
                page.insert_text((55, 55), "Sample Cafe\nPurchase Date: 2026-03-19\nSubtotal: USD 17.50")
                page.insert_text((55, 113), "Amount paid")
                page.insert_text((220, 113), "USD 18.50")
                document.save(source)

            svc = ExpenseService(root / "app")
            svc.save_settings(oracle_url="https://oracle.example.test", approver="Demo", receipt_mode="local")
            self.assertTrue(svc.credentials_ready())
            self.assertEqual(svc.missing_credentials(), [])
            svc.import_receipt_files([str(source)])
            self.assertEqual(svc.analyze_receipts(), {"analyzed": 1})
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

    def test_missing_ocr_pack_returns_an_actionable_error_without_cloud_fallback(self):
        with tempfile.TemporaryDirectory() as temp, patch(
            "browser_automation.analyze_receipts_with_llm", side_effect=AssertionError("Unexpected cloud scan"),
        ), patch("web.service.ExpenseService._get_openai_key", return_value=""):
            root = Path(temp)
            source = root / "synthetic.png"
            Image.new("RGB", (200, 320), "white").save(source)
            svc = ExpenseService(root / "app")
            svc.save_settings(receipt_mode="local")
            svc.import_receipt_files([str(source)])
            self.assertIn("Install the local OCR pack in Settings", svc.analyze_receipts()["error"])
            self.assertEqual(load_analyses_snapshot(svc.app_dir), [])

    def test_install_checks_the_download_before_making_the_pack_available(self):
        valid = b"synthetic model weights"
        weight = _Weight("det/test.onnx", len(valid), hashlib.sha256(valid).hexdigest())
        payload = b"x" * len(valid)
        client = httpx.Client
        with tempfile.TemporaryDirectory() as temp, patch("local_ocr._WEIGHTS", {"Det": weight}), patch(
            "local_ocr._load_engine", return_value=lambda _: SimpleNamespace(txts=("TOTAL USD 18.50",)),
        ) as build, patch("local_ocr.httpx.Client") as create_client:
            create_client.return_value = client(
                transport=httpx.MockTransport(lambda request: httpx.Response(200, content=payload)),
            )
            root = Path(temp)
            with self.assertRaisesRegex(RuntimeError, "integrity check"):
                install_local_ocr(root)
            self.assertFalse(local_ocr_installed(root))
            build.assert_not_called()

            payload = valid
            create_client.return_value = client(
                transport=httpx.MockTransport(lambda request: httpx.Response(200, content=payload)),
            )
            install_local_ocr(root)
            self.assertTrue(local_ocr_installed(root))
