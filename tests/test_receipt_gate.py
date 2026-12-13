"""Verify the model benchmark fails closed without downloading model weights."""
from copy import deepcopy
from unittest import TestCase

from receipt_parity_benchmark import _CASES, _FIXTURES, _summarize, require_baseline


class BenchmarkGateTests(TestCase):
    def setUp(self):
        self.matches = {
            name: {"best_receipt": target, "review_receipts": [review] if review else [],
                   "receipt_payment": amount if target == "ride" else ""}
            for name, _, _, amount, target, review in _CASES
        }
        summary = _summarize(self.matches, 0)
        self.result = {
            "same_extracted_evidence": summary, "image_to_match": summary, "report_errors": [],
            "completed_scans": len(_FIXTURES),
            "fields_exact": dict.fromkeys(("vendor", "receipt_date", "currency", "total_amount"), len(_FIXTURES)),
        }

    def test_missing_negative_wrong_link_reused_payment_and_missing_review_block_release(self):
        require_baseline(self.result)
        for name, replacement in (
            ("no receipt", None),
            ("fare", {"best_receipt": "cafe"}),
            ("separate tip", self.matches["fare"]),
            ("unverified airport descriptor", {}),
        ):
            with self.subTest(name=name):
                matches = dict(self.matches)
                if replacement is None:
                    del matches[name]
                else:
                    matches[name] = replacement
                with self.assertRaises(RuntimeError):
                    require_baseline({**self.result, "image_to_match": _summarize(matches, 0)})

    def test_lost_evidence_or_report_disagreement_blocks_release(self):
        for field in self.result["fields_exact"]:
            with self.subTest(field=field):
                result = deepcopy(self.result)
                result["fields_exact"][field] -= 1
                with self.assertRaises(RuntimeError):
                    require_baseline(result)
        with self.assertRaises(RuntimeError):
            require_baseline({**self.result, "report_errors": ["fare"]})
