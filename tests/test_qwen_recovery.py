"""Offline recovery tests. The subprocess stands in for a streaming CLI."""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import local_qwen as qwen
from local_receipts import analyze_receipts_locally, reread_receipt_for_matching


def receipt(**changes):
    result = dict.fromkeys(qwen.RECEIPT_SCAN_SCHEMA["properties"])
    result.update(vendor="Paper Store", receipt_date="2026-03-19", total_amount=18.5,
                  currency="USD", purchased_items=[], purchase_facts=[], card_payments=[])
    return {**result, **changes}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "paper.png"
        Image.new("RGB", (150, 300), "white").save(self.path)
        ready = patch("local_qwen.local_qwen_installed", return_value=True)
        ready.start()
        self.addCleanup(ready.stop)
        self.reader = qwen.local_reader(self.root)

    def test_stops_a_live_loop_and_retries_only_the_unfinished_list(self):
        first = json.dumps(receipt())[:-3] + '["PRIVATE ' + "same phrase " * 30
        processes, requests = [], []
        popen = subprocess.Popen

        def launch(args, **kwargs):
            requests.append(args)
            # The first worker stays alive after writing a loop. A reader
            # waiting for EOF or failing to drain stderr will hit the timeout.
            code = (
                "import sys,time; sys.stderr.write('x'*200000); "
                f"print({first!r},flush=True); time.sleep(60)"
                if len(requests) == 1 else """print('{"purchase_facts":["Pens"]}')"""
            )
            process = popen([sys.executable, "-c", code], **kwargs)
            processes.append(process)
            return process

        messages = []
        with (patch("local_qwen._exe", return_value=self.root / "qwen"),
              patch("local_qwen.subprocess.Popen", side_effect=launch),
              patch("local_qwen._SCAN_TIMEOUT", 6),
              patch("local_receipts.read_receipt_text", return_value="Total USD 18.50")):
            row, = analyze_receipts_locally([str(self.path)], self.root, on_status=messages.append,
                                            cancel_check=lambda: False)
        self.assertEqual(len(requests), 2)
        self.assertIsNotNone(processes[0].poll())
        self.assertNotEqual(processes[0].returncode, 0)
        retry = requests[1]
        self.assertEqual(json.loads(retry[retry.index("--json-schema") + 1])["required"], ["purchase_facts"])
        self.assertIn("--offline", retry)
        self.assertNotIn("PRIVATE", str(retry) + str(messages))
        self.assertEqual(row["purchase_facts"], ["Pens"])
        self.assertEqual(row["total_amount"], 18.5)
        self.assertNotIn("_local_recovery", row)
        self.assertTrue(any("repeated output" in m and self.path.name in m for m in messages))
        self.assertFalse(any(m.startswith(qwen.LOCAL_WARNING_PREFIX) for m in messages))

    def test_repeated_real_items_are_not_a_generation_loop(self):
        item = {"description": "Tea", "quantity": 1, "line_total": 2.0, "unit_price": 2.0, "currency": "CAD"}
        text = json.dumps(receipt(purchased_items=[item] * 16))
        self.assertEqual(qwen._read_generation(io.BytesIO(text.encode())), (text, False))

    def test_never_reuses_partial_numbers_arrays_or_wrong_types(self):
        for tail in ('"total_amount": 19', '"total_amount": 19.', '"total_amount": true,',
                     '"total_amount": "19",', '"card_payments": [{"amount":3}],',
                     '"purchased_items": [{"description":"Tea"},', '"currency":"US'):
            with self.subTest(tail=tail):
                self.assertEqual(qwen._complete_fields('{"vendor":"A, B",' + tail, qwen.RECEIPT_SCAN_SCHEMA),
                                 {"vendor": "A, B"})
        for invalid in ('{"currency":"USD","currency":"CAD"}', 'junk {"vendor":"Shop"}'):
            self.assertFalse(qwen._complete_fields(invalid, qwen.RECEIPT_SCAN_SCHEMA))

    def test_blank_core_fields_use_one_narrow_request_without_changing_other_evidence(self):
        first = receipt(receipt_date=None, currency="", tax=0, purchase_facts=["Paper"])
        with patch("local_qwen._read_image", side_effect=[
            first, {"receipt_date": "March 19, 2026", "currency": "$", "total_amount": 999},
        ]) as run:
            result = self.reader(self.path, lambda: False)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.kwargs["schema"]["required"], ["receipt_date", "currency"])
        self.assertNotIn(first["vendor"], run.call_args.kwargs["prompt"])
        self.assertEqual(result["receipt_date"], "March 19, 2026")
        self.assertEqual(result["currency"], "$")
        self.assertEqual(result["total_amount"], 18.5)
        self.assertEqual(result["tax"], 0)
        self.assertEqual(result["purchase_facts"], ["Paper"])

    def test_a_complete_scan_with_optional_nulls_does_not_retry(self):
        with patch("local_qwen._read_image", return_value=receipt()) as run:
            self.assertEqual(self.reader(self.path, lambda: False), receipt())
            run.assert_called_once()

    def test_missing_payment_on_crop_has_a_targeted_retry_and_activity_entry(self):
        first = receipt()
        del first["purchased_items"], first["total_amount"]
        messages = []
        with patch("local_qwen._read_image", side_effect=[
            qwen._IncompleteAnswer(fields=first), {"total_amount": 18.5},
        ]) as run:
            row = reread_receipt_for_matching(self.path, self.root, lambda: False,
                                              region="payment", on_status=messages.append)
        self.assertEqual(run.call_args.kwargs["schema"]["required"], ["total_amount"])
        self.assertEqual(row["total_amount"], 18.5)
        self.assertTrue(any("retry completed" in m for m in messages))
        self.assertFalse(any(m.startswith(qwen.LOCAL_WARNING_PREFIX) for m in messages))

    def test_payment_only_fallback_keeps_review_status_without_a_popup(self):
        payment = receipt()
        del payment["purchased_items"], payment["purchase_facts"]
        messages = []
        with (patch("local_qwen._read_image", side_effect=[qwen._ContextLimit(), payment]),
              patch("local_receipts.read_receipt_text", return_value="Total USD 18.50")):
            row, = analyze_receipts_locally([str(self.path)], self.root, on_status=messages.append,
                                            cancel_check=lambda: False)
        self.assertTrue(row["items_incomplete"])
        self.assertTrue(any("skipped the item list" in m for m in messages))
        self.assertFalse(any(m.startswith(qwen.LOCAL_WARNING_PREFIX) for m in messages))

    def test_unrecoverable_answer_does_not_save_partial_data_or_loop(self):
        messages, saved = [], []
        with patch("local_qwen._read_image", side_effect=[qwen._Repetition(fields={"vendor": "Shop"}),
                                                        qwen._IncompleteAnswer()] * 2) as run:
            analyze_receipts_locally([str(self.path)] * 2, self.root, on_status=messages.append,
                                     cancel_check=lambda: False, on_each=saved.append)
        self.assertEqual(run.call_count, 4)
        self.assertEqual(saved, [])
        self.assertEqual(sum(m.startswith(qwen.LOCAL_WARNING_PREFIX) for m in messages), 2)

    def test_cancellation_or_resource_failure_interrupts_field_recovery(self):
        for error in (qwen.LocalScanCancelled(), qwen.LocalResourceError("memory")):
            with self.subTest(error=error), patch("local_qwen._read_image", side_effect=[receipt(vendor=None), error]):
                with self.assertRaises(type(error)):
                    self.reader(self.path, lambda: False)
