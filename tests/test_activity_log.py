"""The Activity summary is brief, but the run log retains the original message."""
import unittest

from web.activity_log import ActivityLog, summarize_activity


class ActivitySummaryTests(unittest.TestCase):
    def test_skipped_charges_are_an_update_not_a_pause(self):
        log = ActivityLog()
        log.set_active_task("Report Submission")
        message = (
            "Step 2: Oracle lists 46 card transactions. 45 of 48 requested charges matched. "
            "Skipping 3 unavailable charge(s). They remain in the app.\n" + "Example Cafe\n" * 3
        )
        log.emit("info", message)
        self.assertEqual(log.get_state()["active_status"], "Continuing with 45 of 48 charges.")
        [entry], _ = log.get_entries_since()
        self.assertEqual(entry.summary.details_label, "View skipped charges")
        self.assertEqual(entry.message, message)

    def test_no_matches_is_not_described_as_continuing(self):
        message = "Step 2: Oracle lists 12 card transactions. 0 of 3 requested charges matched.\nItem 1"
        issue = summarize_activity("error", message, oracle_step="Report wizard")
        self.assertIn("None of the 3", issue.headline)
        self.assertIn("card account", issue.guidance)
        self.assertEqual(issue.details_label, "View unmatched charges")

    def test_long_or_technical_errors_keep_diagnostics_out_of_the_headline(self):
        for message in ("Traceback (most recent call last):\n  File example.py", "Locator.click: " + "x" * 300,
                        "targets_total=4 rows_failed=2", "z" * 3000):
            with self.subTest(message=message[:24]):
                issue = summarize_activity("error", message, "Matching")
                self.assertIn("Matching", issue.headline)
                self.assertLess(len(issue.headline), 100)
                self.assertNotIn(message[:20], issue.headline)

    def test_short_messages_and_actionable_explanations_are_preserved(self):
        self.assertEqual(summarize_activity("info", "Completed.").headline, "Completed.")
        cause = "Could not read the receipt."
        self.assertEqual(summarize_activity("error", cause + "\nTraceback (most recent call last):").headline, cause)
        issue = summarize_activity("error", "Oracle changed the transaction list.", oracle_step="Report wizard")
        self.assertIn("card list changed", issue.headline)
        self.assertIn("Try again", issue.guidance)
        issue = summarize_activity("error", "Page.goto: Timeout 4000ms exceeded.", oracle_step="Oracle sign-in")
        self.assertIn("too long", issue.headline)
