"""Rescan should see the same approvals as Matching, including after a restart."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from expense_lines_cache import (
    load_approved_matches, load_receipt_line_matches, save_analyses_snapshot, save_approved_matches,
    save_expense_lines_cache, save_receipt_line_matches,
)
from receipt_ai import ReceiptAIConfig
from web.activity_log import ActivityLog
from web.service import ExpenseService

OFFLINE = ReceiptAIConfig("", "")


class RescanStateTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.service = ExpenseService(self.home)
        self.paths = [str(self.home / name) for name in ("lunch.jpg", "counter.jpg")]
        for path in self.paths:
            Path(path).touch()
        self.lines = [
            dict(line_id=lid, merchant_name="Birch Bakery", transaction_date="2025-03-17",
                 amount="12.40", currency="USD") for lid in ("first", "second")
        ]
        self.scans = [
            dict(source_file=self.paths[0], vendor="Birch Bakery", receipt_date="2025-03-17",
                 currency="USD", total_amount=12.4),
            dict(source_file=self.paths[1], vendor="Harbor Press", receipt_date="2025-03-18",
                 currency="USD", total_amount=31),
        ]
        save_expense_lines_cache(self.home, self.lines[:1])
        save_analyses_snapshot(self.home, self.scans)
        self.approval = {"source_file": self.paths[1], "approved": True}
        self.events = ActivityLog()
        self.enterContext(patch("web.activity_log.activity_log", self.events))

    def test_old_cleared_approval_does_not_block_one_selected_row_or_a_full_run(self):
        for single in (True, False):
            with self.subTest(single=single):
                save_receipt_line_matches(self.home, {"first": {
                    "best_receipt": None, "confidence": .35, "reason": "Approved from the displayed receipt suggestion.",
                }})
                save_approved_matches(self.home, {"first": self.approval, "other": self.approval})
                self.assertFalse(self.service.get_transactions()[0].approved)
                if single:
                    result = self.service.rescan_lines_for_match(["first"], ai=OFFLINE)
                    self.assertIn("1/1", self.events.get_state()["progress_label"])
                else:
                    result = self.service.run_full_matching_pipeline(ai=OFFLINE)
                self.assertEqual(result["deterministic_updated"], 1)
                row, = ExpenseService(self.home).get_transactions()
                self.assertEqual(row.matched_receipt, self.paths[0])
                self.assertFalse(row.approved)
                self.assertEqual(load_approved_matches(self.home), {"other": self.approval})

    def test_stale_approval_cannot_transfer_to_a_new_match_even_on_the_same_path(self):
        for prior in ({}, {"first": {"best_receipt": None, "confidence": .12}},
                      {"first": {"best_receipt": self.paths[1], "confidence": .90}}):
            with self.subTest(prior=prior):
                save_receipt_line_matches(self.home, prior)
                save_approved_matches(self.home, {"first": {"source_file": self.paths[0], "approved": True}})
                self.service.rescan_lines_for_match(["first"], ai=OFFLINE)
                row, = self.service.get_transactions()
                self.assertEqual(row.matched_receipt, self.paths[0])
                self.assertFalse(row.approved)
                self.assertFalse(load_approved_matches(self.home))

    def test_explicit_approval_of_a_weak_displayed_receipt_survives_reload(self):
        path = self.paths[1]
        save_receipt_line_matches(self.home, {"first": {
            "decision": "review", "review_receipts": [path], "suggestion_scores": {path: 34},
        }})
        self.assertEqual(self.service.approve_matches(["first"], displayed_receipts={"first": path}), 1)
        reopened = ExpenseService(self.home)
        row, = reopened.get_transactions()
        self.assertTrue(row.approved)
        self.assertEqual(row.matched_receipt, path)
        self.assertEqual(row.match_confidence, .34)
        self.assertEqual(reopened.rescan_lines_for_match(["first"], ai=OFFLINE)["deterministic_updated"], 0)
        self.assertEqual(reopened.unapprove_matches(["first"]), 1)
        self.assertEqual(reopened.rescan_lines_for_match(["first"], ai=OFFLINE)["deterministic_updated"], 1)
        self.assertFalse(reopened.get_transactions()[0].approved)

    def test_automatic_weak_link_is_never_promoted_by_an_orphan_approval(self):
        save_receipt_line_matches(self.home, {"first": {
            "best_receipt": self.paths[1], "confidence": .34, "auto_matched": True,
        }})
        save_approved_matches(self.home, {"first": self.approval})
        self.assertFalse(load_receipt_line_matches(self.home)["first"]["best_receipt"])
        self.assertFalse(self.service.get_transactions()[0].approved)

    def test_approved_and_missing_rows_show_why_they_are_kept(self):
        save_expense_lines_cache(self.home, self.lines)
        self.service.set_manual_match("first", self.paths[1])
        self.service.mark_receipt_missing("second")
        messages = []
        self.service.rescan_lines_for_match(["first", "second"], messages.append, ai=OFFLINE)
        self.assertIn("2 selected", messages[-1])
        self.assertIn("1 approved", messages[-1])
        self.assertIn("1 marked", messages[-1])
        self.assertTrue(self.service.get_transactions()[0].approved)
        self.assertTrue(self.service.get_transactions()[1].receipt_missing)
