"""Replay fictional PDF batches through the scanner, matcher and report view offline."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from expense_lines_cache import (
    load_analyses_snapshot, load_approved_matches, load_receipt_line_matches, save_expense_lines_cache,
)
from matching.payments import separate_card_payments
from receipt_ai import ReceiptAIConfig, receipt_scan_conflicts
from web.service import ExpenseService


CORPUS = Path(__file__).with_name("receipts")


def make_pdf(text, copy):
    with pymupdf.open() as doc:
        doc.new_page().insert_text((40 + copy, 45), text)
        return doc.tobytes()


class ReceiptCorpus(unittest.TestCase):
    def replay(self, case, reverse):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = ExpenseService(root)
            service._settings_path().write_text(json.dumps({
                "portal_expense_types": ["Meals", "Office Supplies", "Hotel", "Training"],
                "generate_rich_descriptions": True,
            }))
            lines = [
                dict(line_id=key, merchant_name=row["merchant"], transaction_date=row["date"],
                     currency=row["currency"], amount=row["amount"])
                for key, row in case["lines"].items()
            ]
            paths = {}
            for key, receipt in case["receipts"].items():
                for copy in range(receipt.get("copies", 1)):
                    path = service.import_uploaded_content(f"{key}-{copy}.pdf", make_pdf(receipt["text"], copy))
                    self.assertIsNotNone(path)
                    paths[path] = key
            self.assertEqual(set(paths.values()), set(case["receipts"]))
            files = list(paths)
            if reverse:
                lines.reverse()
                files.reverse()
            save_expense_lines_cache(root, lines)
            scan = service.rescan_receipts(files, ai=ReceiptAIConfig("", "", mode="local"))
            self.assertEqual(scan.get("rescanned"), len(paths))
            scans = load_analyses_snapshot(root)
            self.assertCountEqual((s["source_file"] for s in scans), paths.keys())
            for receipt in scans:
                key = paths[receipt["source_file"]]
                expected = case["receipts"][key]
                self.assertEqual(
                    (receipt["vendor"], receipt["receipt_date"], receipt["currency"], receipt["total_amount"]),
                    (expected["vendor"], expected["date"], expected["currency"], expected["total"]), key,
                )
                self.assertFalse(receipt_scan_conflicts(receipt), key)
                self.assertCountEqual(
                    [(p.currency, float(p.amount)) for p in separate_card_payments(receipt)],
                    [(expected["currency"], amount) for amount in expected.get("payments", [])], key,
                )

            # A blank provider key selects the production rules-only matching path.
            result = service.run_full_matching_pipeline(ai=ReceiptAIConfig("", "", generate_rich_descriptions=True))
            self.assertEqual(result.get("total"), len(lines))
            saved = load_receipt_line_matches(root)
            rows = service.get_transactions()
            self.assertCountEqual((r.line_id for r in rows), case["lines"].keys())
            selected = {}
            used = {}
            for row in rows:
                key = row.line_id
                label = case["lines"][key]
                target = label["expect"]
                raw = saved[key]
                self.assertEqual(paths[raw["best_receipt"]] if raw.get("best_receipt") else None, target, key)
                self.assertEqual(paths[row.matched_receipt] if row.matched_receipt else None, target, key)
                if "type" in label:
                    self.assertEqual(row.expense_type, label["type"], key)
                if "description" in label:
                    self.assertIn(label["description"], row.rich_description.casefold(), key)
                if target is not None:
                    payment = raw.get("receipt_payment", "")
                    self.assertEqual(payment, label.get("payment", ""), key)
                    # Even different files representing one purchase share a payment budget.
                    prior = used.setdefault(target, set())
                    self.assertFalse(prior and (not payment or "" in prior or payment in prior), key)
                    prior.add(payment)
                    selected[key] = Path(row.matched_receipt).name
            self.assertFalse(load_approved_matches(root))
            return selected

    def test_labeled_batches(self):
        batches = sorted(CORPUS.glob("*.json"))
        self.assertTrue(batches, "Missing receipt corpus")
        with (
            patch("socket.socket.connect", side_effect=AssertionError("Receipt replay must stay offline")),
            patch("local_receipts.local_reader", side_effect=AssertionError("Unexpected fallback to vision")),
            patch("browser_automation.build_openai_client", side_effect=AssertionError("Unexpected API call")),
        ):
            for path in batches:
                with self.subTest(batch=path.stem):
                    case = json.loads(path.read_text(encoding="utf-8"))
                    labels = [line["expect"] for line in case["lines"].values()]
                    self.assertIn(None, labels, "Include a near miss")
                    self.assertTrue(any(labels), "Include a positive link")
                    links = self.replay(case, reverse=False)
                    self.assertEqual(links, self.replay(case, reverse=True), "Order changed the selected payment")
                    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
                        with open(summary, "a", encoding="utf-8") as output:
                            print(f"- {path.stem} passed in both orders | {len(case['receipts'])} purchases | "
                                  f"{len(links)} links | {labels.count(None)} correct rejections", file=output)
