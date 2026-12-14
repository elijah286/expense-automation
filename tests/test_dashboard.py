import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from expense_lines_cache import (
    save_analyses_snapshot,
    save_approved_matches,
    save_expense_lines_cache,
    save_receipt_line_matches,
)
from persistence.atomic_json import atomic_write_json
from receipt_ai import ReceiptAIConfig
from web.service import ExpenseService


class DashboardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.service = ExpenseService(self.root)

    def test_receipt_gap_requires_a_current_matching_result(self):
        receipt = self.root / "receipt.png"
        receipt.touch()
        analyses = [{"source_file": str(receipt), "vendor": "Example Shop", "total_amount": 15}]
        save_analyses_snapshot(self.root, analyses)
        save_expense_lines_cache(self.root, [{"line_id": "one", "merchant_name": "Sample Cafe", "amount": "42.00"}])

        def receipt_status():
            stats = self.service.get_dashboard_stats()
            return stats.total_receipts, stats.not_assessed, stats.needs_receipt

        self.assertEqual(receipt_status(), (1, 1, 0))
        ai = ReceiptAIConfig("fixture", "", mode="local")
        self.service.run_full_matching_pipeline(ai=ai)
        self.assertEqual(receipt_status(), (1, 0, 1))

        uploaded = self.service.import_uploaded_content("later.png", b"new receipt")
        self.assertEqual(receipt_status(), (2, 1, 0))
        save_analyses_snapshot(self.root, [*analyses, {"source_file": uploaded, "vendor": "Another Shop"}])
        self.assertEqual(receipt_status(), (2, 1, 0))
        self.service.run_full_matching_pipeline(ai=ai)
        self.assertEqual(receipt_status(), (2, 0, 1))

    def test_review_ready_and_receipt_exception_have_distinct_counts(self):
        receipt = self.root / "available.png"
        receipt.touch()
        gone = self.root / "removed.png"
        atomic_write_json(self.service._settings_path(), {"portal_expense_types": ["Hotel"]})
        save_analyses_snapshot(self.root, [{"source_file": str(path)} for path in (receipt, gone)])
        grouped = ["ready", "exception", "candidate", "approval", "gone", "no-category"]
        save_expense_lines_cache(self.root, [{"line_id": key} for key in [*grouped, "unassigned"]])
        report = self.service.create_expense_report_group("Travel")
        self.service.assign_transactions_to_report(grouped, report.id)
        linked = {"best_receipt": str(receipt), "confidence": 0.95, "suggested_expense_type": "Hotel"}
        save_receipt_line_matches(self.root, {
            "ready": linked,
            "exception": {"reason": "Marked as receipt missing by user.", "suggested_expense_type": "Hotel"},
            "candidate": {"review_receipts": [str(receipt)], "decision": "no_match"},
            "approval": linked,
            "gone": {**linked, "best_receipt": str(gone)},
            "no-category": {**linked, "suggested_expense_type": ""},
            "unassigned": linked,
        })
        save_approved_matches(self.root, {
            **{key: {"source_file": str(receipt)} for key in ("ready", "no-category", "unassigned")},
            "approval": {"source_file": str(gone)},
            "not-in-active-cache": {"source_file": str(receipt)},
        })

        stats = self.service.get_dashboard_stats()
        self.assertEqual((stats.total_transactions, stats.total_receipts), (7, 1))
        self.assertEqual((stats.ready, stats.needs_review, stats.needs_receipt), (2, 2, 1))
        self.assertEqual((stats.needs_expense_type, stats.needs_report, stats.not_assessed), (1, 1, 0))

    def test_suggest_expense_types_does_not_retry_receipt_matching(self):
        atomic_write_json(self.service._settings_path(), {"portal_expense_types": ["Hotel"]})
        save_expense_lines_cache(self.root, [
            {"line_id": "marked", "merchant_name": "Sample Vendor"},
            {"line_id": "still-unmatched", "merchant_name": "Sample Vendor"},
        ])
        self.service.mark_receipt_missing("marked")
        stats = self.service.get_dashboard_stats()
        self.assertEqual(stats.auto_match_line_ids, ["still-unmatched"])
        self.assertEqual(stats.expense_details_line_ids, ["marked"])
        with patch("web.service.suggest_receipt_details", return_value={"suggested_expense_type": "Hotel"}) as suggest:
            self.service.suggest_expense_details_for_lines(
                stats.expense_details_line_ids, ai=ReceiptAIConfig("fixture", "test-key"),
            )
        suggest.assert_called_once()
        self.assertIsNone(suggest.call_args.args[1])
        rows = {row.line_id: row for row in self.service.get_transactions()}
        self.assertTrue(rows["marked"].receipt_missing)
        self.assertEqual(rows["marked"].expense_type, "Hotel")
        self.assertTrue(rows["still-unmatched"].auto_match_eligible)


if __name__ == "__main__":
    unittest.main()
