import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from expense_lines_cache import (
    load_receipt_line_matches,
    save_analyses_snapshot,
    save_approved_matches,
    save_expense_lines_cache,
    save_receipt_line_matches,
)
from receipt_ai import ReceiptAIConfig
from receipt_matching import match_one_expense_line_to_receipts
from web.service import ExpenseService


LINE = {
    "line_id": "line-1", "merchant_name": "TST *River Cafe", "transaction_date": "2026-03-15",
    "amount": "18.50", "currency": "USD",
}
RECEIPT = {
    "source_file": "/sample/river.pdf", "vendor": "River Café LLC", "receipt_date": "2026-03-10",
    "total_amount": 18.50, "currency": "USD",
}


class ReceiptMatchingTests(unittest.TestCase):
    def setUp(self):
        self.sdk = MagicMock()
        self.responses = self.sdk.__enter__.return_value.responses
        mocked_client = patch("receipt_matching.build_openai_client", return_value=self.sdk)
        self.build = mocked_client.start()
        self.addCleanup(mocked_client.stop)

    def _respond(self, decision, candidate_id=None, **extra):
        self.responses.create.return_value.output_text = json.dumps({
            "decision": decision, "candidate_id": candidate_id, **extra,
        })

    def _match(self, analyses, transactions=None):
        return match_one_expense_line_to_receipts(
            api_key="test-key", model="gpt-4.1-mini", line=LINE, analyses=analyses,
            transactions=transactions,
        )

    def test_explicit_abstention_never_links_a_receipt_mentioned_in_prose(self):
        for decision in ("review", "no_match"):
            with self.subTest(decision=decision):
                self._respond(decision, reason="Rejected river.pdf; receipt missing", confidence=0.99)
                result = self._match([RECEIPT])
                self.assertIsNone(result["best_receipt"])
                self.assertEqual(result["decision"], decision)
                self.assertNotIn("receipt missing", result["reason"].lower())

    def test_shortlist_matches_a_shown_foreign_card_charge_without_sending_paths_or_guesses(self):
        self._respond("match", "r1")
        dcc = {
            **RECEIPT, "currency": "EUR", "total_amount": 15, "card_charged_amount": 18.50,
            "card_charged_currency": "USD", "estimated_usd_total": 9999, "notes": "private text",
        }
        unrelated = {**RECEIPT, "vendor": "Unrelated Hotel", "total_amount": 880, "source_file": "/sample/other.pdf"}
        invalid = [{**unrelated, "source_file": f"/sample/{i}.pdf"} for i in range(10)]
        result = self._match([*invalid, dcc])
        self.assertEqual(result["best_receipt"], RECEIPT["source_file"])
        request = self.responses.create.call_args.kwargs
        self.assertNotIn("/sample", request["input"])
        self.assertNotIn("private text", request["input"])
        self.assertNotIn("9999", request["input"])
        self.assertNotIn("Unrelated Hotel", request["input"])
        fmt = request["text"]["format"]
        self.assertTrue(fmt["strict"])
        self.assertEqual(fmt["schema"]["properties"]["candidate_id"]["enum"], ["r1", None])

    def test_conflicts_guessed_fx_and_ties_can_never_create_a_link(self):
        for label, analyses, transactions in (
            ("wrong merchant", [{**RECEIPT, "vendor": "Oak Cafe"}], None),
            ("old receipt", [{**RECEIPT, "receipt_date": "2026-01-10"}], None),
            ("unknown date", [{**RECEIPT, "receipt_date": None}], None),
            ("guessed FX", [{**RECEIPT, "currency": "EUR", "estimated_usd_total": 18.50}], None),
            ("two receipts", [RECEIPT, {**RECEIPT, "source_file": "/sample/copy.pdf"}], None),
            ("two transactions", [RECEIPT], [LINE, {**LINE, "line_id": "line-2"}]),
        ):
            with self.subTest(case=label):
                result = self._match(analyses, transactions)
                self.assertIsNone(result["best_receipt"])
                self.assertEqual(result["decision"], "review")
        self.build.assert_not_called()

    def test_model_cannot_override_a_review_only_candidate_or_invent_an_id(self):
        alternate = {**RECEIPT, "source_file": "/sample/other.pdf", "vendor": "Oak Cafe"}
        self._respond("match", "r2")
        self.assertIsNone(self._match([RECEIPT, alternate])["best_receipt"])
        self._respond("match", "invented")
        with self.assertRaisesRegex(RuntimeError, "outside the shortlist"):
            self._match([RECEIPT, alternate])

    def test_web_rescan_removes_only_the_unapproved_old_link_and_persists_review_reason(self):
        self._respond("review", reason="Rejected river.pdf")
        with tempfile.TemporaryDirectory() as temp:
            app_dir = Path(temp)
            service = ExpenseService(app_dir)
            other_line = {**LINE, "line_id": "line-2", "merchant_name": "Oak Cafe"}
            other_receipt = {**RECEIPT, "source_file": "/sample/approved.pdf", "vendor": "Oak Cafe"}
            save_expense_lines_cache(app_dir, [LINE, other_line])
            save_analyses_snapshot(app_dir, [RECEIPT, other_receipt])
            initial = {
                "line-1": {"best_receipt": RECEIPT["source_file"], "confidence": 0.9},
                "line-2": {"best_receipt": other_receipt["source_file"], "confidence": 0.9},
            }
            save_receipt_line_matches(app_dir, initial)
            save_approved_matches(app_dir, {"line-2": {"source_file": other_receipt["source_file"], "approved": True}})
            summary = service.rescan_lines_for_match(
                ["line-1", "line-2"], ai=ReceiptAIConfig("gpt-4.1-mini", "test-key"),
            )
            self.assertEqual(summary, {"deterministic_updated": 0, "llm_updated": 0})
            saved = load_receipt_line_matches(app_dir)
            self.assertIsNone(saved["line-1"]["best_receipt"])
            self.assertIn("Review needed", saved["line-1"]["reason"])
            self.assertEqual(saved["line-2"], initial["line-2"])
