import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from expense_lines_cache import (
    load_analyses_snapshot,
    load_expense_lines_cache,
    load_pending_deletions,
    load_receipt_line_matches,
    save_analyses_snapshot,
    save_approved_matches,
    save_expense_lines_cache,
    save_pending_deletions,
    save_receipt_line_matches,
    save_submitted_receipts,
    soft_delete_report,
)
from persistence.atomic_json import atomic_write_json
from persistence.report_history import ReportHistoryStore
from receipt_ai import ReceiptAIConfig
from web.manual_expenses import ManualExpenseStore
from web.service import ExpenseService


LOCAL_AI = ReceiptAIConfig("", "", mode="local")


class ReportHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.svc = ExpenseService(self.root)
        self.receipt = self.root / "receipt.png"
        self.receipt.write_bytes(b"original receipt bytes")
        self.pdf = self.root / "receipt.pdf"
        self.pdf.write_bytes(b"original PDF bytes")
        self.report = self.svc.create_expense_report_group("Conference")
        save_expense_lines_cache(self.root, [{
            "line_id": "one", "merchant_name": "Hotel One", "transaction_date": "2026-10-12",
            "amount": "89.40", "currency": "USD", "justification": "Customer meeting",
        }])
        self.svc.assign_transactions_to_report(["one"], self.report.id)
        save_receipt_line_matches(self.root, {
            "one": {
                "best_receipt": str(self.receipt), "confidence": 0.99,
                "reason": "exact", "suggested_expense_type": "Hotel",
            },
        })
        save_approved_matches(self.root, {"one": {"source_file": str(self.receipt)}})
        atomic_write_json(self.root / "state.json", {"receipt_paths": [str(self.receipt), str(self.pdf)]})
        self.svc.assign_receipts_to_report([str(self.pdf)], self.report.id)
        save_analyses_snapshot(self.root, [{
            "source_file": str(self.receipt), "vendor": "Hotel One", "total_amount": "89.40",
            "receipt_date": "2026-10-12", "notes": "Breakfast included",
        }])
        atomic_write_json(self.root / "vendor_expense_types.json", {
            "hotel one": "Hotel",
        })
        atomic_write_json(self.svc._settings_path(), {"portal_expense_types": ["Hotel"]})

    def expire(self):
        pending = load_pending_deletions(self.root)
        for entry in pending.values():
            entry["delete_after"] = "2000-01-01T00:00:00+00:00"
        save_pending_deletions(self.root, pending)

    def test_named_draft_skips_missing_charges_in_history_and_deferred_cleanup(self):
        atomic_write_json(self.svc._settings_path(), {
            "legacy_url": "https://oracle.example.test", "approver": "Manager",
            "portal_expense_types": ["Hotel"],
        })
        lines, _ = load_expense_lines_cache(self.root)
        save_expense_lines_cache(self.root, [*lines, dict(lines[0], line_id="missing", amount="95.00")])
        self.svc.assign_transactions_to_report(["missing"], self.report.id)
        save_receipt_line_matches(self.root, {
            **load_receipt_line_matches(self.root),
            "missing": {"best_receipt": str(self.pdf), "confidence": 0.99, "suggested_expense_type": "Hotel"},
        })
        self.svc.approve_matches(["one", "missing"])

        def prepare(url, payload, **kwargs):
            self.assertCountEqual([line.line_id for line in payload.lines], ["one", "missing"])
            payload.lines = [line for line in payload.lines if line.line_id != "missing"]
            return {"transactions_selected": 1}

        submitter = Mock(_cdp_http_url=None, scraped_expense_type_options=[])
        submitter.submit.side_effect = prepare
        with patch("browser.submitter.ReportSubmitter", return_value=submitter):
            result = self.svc.run_submission(self.report.id)
        self.assertEqual(result["excluded_card_line_ids"], ["missing"])
        self.svc._save_submission_state({"completed": True, "report_id": "another-report"})
        self.assertEqual(self.svc.excluded_report_line_count(self.report.id), 1)
        saved = self.svc.mark_report_submitted(self.report.id)
        history = self.svc.history.get(saved["history_id"])
        self.assertEqual([row["id"] for row in history["expenses"]], ["one"])
        self.assertEqual([row["filename"] for row in history["receipts"]], ["receipt.png"])
        self.assertEqual(saved["line_count"], 1)
        self.expire()
        self.svc.purge_expired()
        self.assertEqual([row["line_id"] for row in load_expense_lines_cache(self.root)[0]], ["missing"])
        self.assertTrue(self.svc.get_transactions()[0].approved)
        self.assertTrue(self.pdf.exists())

    def test_snapshot_survives_original_edits_purge_and_restart(self):
        self.assertCountEqual([doc.source_file for doc in self.svc.get_receipts()], [str(self.receipt), str(self.pdf)])
        result = self.svc.mark_report_submitted(self.report.id)
        snapshot = self.svc.history.get(result["history_id"])
        self.assertEqual(snapshot["report_name"], "Conference")
        self.assertEqual(snapshot["expenses"][0]["description"], "Customer meeting")
        self.assertEqual(snapshot["expenses"][0]["expense_type"], "Hotel")
        self.assertEqual(len(snapshot["receipts"]), 2)
        self.assertEqual(load_expense_lines_cache(self.root)[0], [])
        self.assertEqual(self.svc.get_expense_report_groups(), [])
        self.assertEqual(self.svc.get_receipts(), [])
        self.receipt.write_bytes(b"replaced image")
        self.expire()
        self.assertEqual(len(self.svc.purge_expired()), 1)
        self.assertFalse(self.receipt.exists())
        self.assertTrue(self.pdf.exists())  # Direct assignments are not deleted by legacy cleanup.
        restarted = ExpenseService(self.root)
        self.assertEqual(restarted.get_receipts(), [])
        self.assertEqual(restarted.get_unavailable_receipt_files(), [])
        self.assertEqual(restarted.history.list(), [snapshot])
        files = {
            r["filename"]: restarted.history.receipt_path(snapshot["id"], r["id"]).read_bytes()
            for r in snapshot["receipts"]
        }
        self.assertEqual(files["receipt.png"], b"original receipt bytes")
        self.assertEqual(files["receipt.pdf"], b"original PDF bytes")

    def test_snapshot_uses_the_approved_receipt_description(self):
        matches = load_receipt_line_matches(self.root)
        matches["one"]["rich_description"] = "One-night stay at Hotel One"
        save_receipt_line_matches(self.root, matches)

        result = self.svc.mark_report_submitted(self.report.id)
        snapshot = self.svc.history.get(result["history_id"])
        self.assertEqual(snapshot["expenses"][0]["description"], "One-night stay at Hotel One")

    def test_restore_and_resubmit_preserve_separate_immutable_snapshots(self):
        first = self.svc.mark_report_submitted(self.report.id)["history_id"]
        before = self.svc.history.get(first)
        self.assertEqual(self.svc.get_receipts(), [])
        self.assertEqual(self.svc.restore_report(self.report.id)["restored_lines"], 1)
        self.assertCountEqual([doc.source_file for doc in self.svc.get_receipts()], [str(self.receipt), str(self.pdf)])
        self.svc.rename_expense_report_group(self.report.id, "Changed name")
        self.receipt.write_bytes(b"updated receipt")
        second = self.svc.mark_report_submitted(self.report.id, keep_documents=True)["history_id"]
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.svc.history.list()), 2)
        self.assertEqual(self.svc.history.get(first), before)
        self.assertEqual(self.svc.history.get(second)["report_name"], "Changed name")
        self.assertIn("error", self.svc.mark_report_submitted(self.report.id))
        self.assertEqual(len(self.svc.history.list()), 2)
        self.expire()
        self.svc.purge_expired()
        self.assertCountEqual(
            [doc.source_file for doc in ExpenseService(self.root).get_receipts()],
            [str(self.receipt), str(self.pdf)],
        )

    def test_legacy_keep_choice_survives_purge_without_editing_history(self):
        save_submitted_receipts(self.root, {str(self.receipt): {"line_id": "one"}})
        history_id = self.svc.history.create({
            "report_id": self.report.id, "submitted_at": "2000-01-01",
            "receipts": [{"source_file": str(self.receipt)}, {"source_file": str(self.pdf)}],
        })
        before = self.svc.history.get(history_id)
        soft_delete_report(self.root, self.report.id, keep_documents=True, history_id=history_id)
        self.expire()
        self.svc.purge_expired()

        restarted = ExpenseService(self.root)
        self.assertEqual(restarted.history.get(history_id), before)
        self.assertCountEqual([doc.source_file for doc in restarted.get_receipts()], [str(self.receipt), str(self.pdf)])
        self.assertTrue(restarted.get_receipt_by_path(str(self.receipt)).scannable)
        group = restarted.create_expense_report_group("Another report")
        restarted.assign_receipts_to_report([str(self.pdf)], group.id)
        restarted.mark_report_submitted(group.id)
        self.assertEqual([doc.source_file for doc in restarted.get_receipts()], [str(self.receipt)])

    def test_old_archive_is_excluded_from_scan_inputs_and_clear_scan_data(self):
        archived_scan = self.root / "archive-only.png"
        archived_scan.touch()
        older_id = self.svc.history.create({
            "report_id": "older-report", "submitted_at": "2026-01-01",
            "receipts": [{"source_file": str(self.pdf)}, {"source_file": str(archived_scan)}],
        })
        archive_copy = str(self.svc.history.receipt_path(older_id, "0"))
        active, = load_analyses_snapshot(self.root)
        save_analyses_snapshot(self.root, [active, {"source_file": str(archived_scan)}, {"source_file": archive_copy}])

        self.assertEqual([doc.source_file for doc in self.svc.get_receipts()], [str(self.receipt)])
        with patch.object(self.svc, "_scan_receipt_files") as scan:
            self.assertEqual(self.svc.analyze_receipts(ai=LOCAL_AI)["analyzed"], 0)
            error = self.svc.rescan_receipts([str(self.pdf), archive_copy], ai=LOCAL_AI)
            self.assertIn("archived receipt", error["error"])
            scan.assert_not_called()
        self.assertTrue(self.svc.clear_receipt_analyses())
        state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn(str(archived_scan), state["receipt_paths"])
        self.assertNotIn(archive_copy, state["receipt_paths"])
        self.assertEqual([doc.source_file for doc in ExpenseService(self.root).get_receipts()], [str(self.receipt)])

    def test_scan_completed_after_archive_does_not_repopulate_cache(self):
        def finish_scan(paths, _ai, _log, *, on_each, **_kwargs):
            self.assertEqual(paths, [str(self.pdf)])
            self.svc.mark_report_submitted(self.report.id)
            self.expire()
            self.svc.purge_expired()
            result = {"source_file": str(self.pdf)}
            on_each(result)
            return [result]

        with patch.object(self.svc, "_scan_receipt_files", side_effect=finish_scan):
            self.assertEqual(self.svc.analyze_receipts(ai=LOCAL_AI), {"analyzed": 0})
        self.assertEqual(load_analyses_snapshot(self.root), [])
        self.assertEqual(self.svc.get_receipts(), [])

    def test_archived_links_are_not_repaired_approved_or_matched_again(self):
        self.svc.mark_report_submitted(self.report.id)
        self.expire()
        self.svc.purge_expired()
        fresh_dir = self.root / "new"
        fresh_dir.mkdir()
        fresh = fresh_dir / self.receipt.name
        fresh.touch()
        evidence = {"vendor": "Hotel One", "receipt_date": "2026-10-12", "total_amount": "89.40", "currency": "USD"}
        save_analyses_snapshot(self.root, [
            {**evidence, "source_file": str(self.pdf)}, {**evidence, "source_file": str(fresh)},
        ])
        save_expense_lines_cache(self.root, [{
            "line_id": "stale", "merchant_name": "Hotel One", "transaction_date": "2026-10-12",
            "amount": "89.40", "currency": "USD",
        }, {"line_id": "review", "merchant_name": "Other merchant", "amount": "42", "currency": "USD"}])
        group = self.svc.create_expense_report_group("New report")
        self.svc.assign_transactions_to_report(["stale"], group.id)
        save_receipt_line_matches(self.root, {
            "stale": {"best_receipt": self.receipt.as_uri(), "confidence": 0.99, "reason": "exact"},
            "review": {"review_receipts": [str(self.pdf), str(fresh)],
                       "review_receipt_scores": {str(self.pdf): 50, str(fresh): 33}},
        })
        save_approved_matches(self.root, {"stale": {"source_file": str(self.pdf), "approved": True}})

        self.assertEqual(load_receipt_line_matches(self.root)["stale"]["best_receipt"], self.receipt.as_uri())
        stale, review = self.svc.get_transactions()
        self.assertFalse(stale.matched_receipt)
        self.assertFalse(stale.approved)
        self.assertEqual(review.review_receipt_scores, {str(fresh): 33})
        self.assertEqual(self.svc.approve_matches(["stale"]), 0)
        self.assertEqual(self.svc.approve_all_high_confidence(), 0)
        self.assertFalse(self.svc.get_report_readiness(group.id).submittable)
        atomic_write_json(self.svc._settings_path(), {"legacy_url": "https://oracle.example.test", "approver": "Demo"})
        with patch("browser.submitter.ReportSubmitter") as submitter:
            with self.assertRaisesRegex(RuntimeError, "no transactions ready"):
                self.svc.run_submission(group.id)
            submitter.assert_not_called()
        self.assertIn("no transactions ready", self.svc.prepare_report_for_submission(group.id)["error"])

        outcome = self.svc.run_full_matching_pipeline(ai=LOCAL_AI)
        self.assertEqual(outcome["deterministic_updated"], 1)
        self.assertEqual(load_receipt_line_matches(self.root)["stale"]["best_receipt"], str(fresh))

    def test_explicit_reimport_does_not_reuse_a_purged_archived_path(self):
        source = self.svc.import_uploaded_content("hotel.png", b"original hotel receipt")
        self.svc.set_manual_match("one", source)
        history_id = self.svc.mark_report_submitted(self.report.id)["history_id"]
        self.expire()
        self.svc.purge_expired()
        self.assertFalse(Path(source).exists())
        self.assertEqual([doc.source_file for doc in self.svc.get_receipts()], [str(self.receipt)])

        readded = self.svc.import_uploaded_content("hotel.png", b"explicit upload")
        external = self.root / "hotel.png"
        external.write_bytes(b"explicit file import")
        self.assertEqual(self.svc.import_receipt_files([str(external)]), 1)
        paths = {doc.source_file for doc in ExpenseService(self.root).get_receipts()}
        self.assertNotIn(source, paths)
        self.assertIn(readded, paths)
        self.assertEqual(
            {Path(path).read_bytes() for path in paths - {str(self.receipt)}},
            {b"explicit upload", b"explicit file import"},
        )
        archived = next(r for r in self.svc.history.get(history_id)["receipts"] if r["filename"] == "hotel.png")
        self.assertEqual(self.svc.history.receipt_path(history_id, archived["id"]).read_bytes(), b"original hotel receipt")

    def test_missing_receipt_aborts_before_hiding_report(self):
        self.receipt.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "Cannot preserve receipt"):
            self.svc.mark_report_submitted(self.report.id)
        self.assertEqual(len(self.svc.get_expense_report_groups()), 1)
        self.assertEqual(len(load_expense_lines_cache(self.root)[0]), 1)
        self.assertEqual(self.svc.history.list(), [])
        self.assertEqual(list(self.svc.history.root.iterdir()), [])

    def test_copy_failure_leaves_active_data_and_no_partial_history(self):
        with patch("persistence.report_history.shutil.copyfile", side_effect=OSError("Disk full")):
            with self.assertRaisesRegex(OSError, "Disk full"):
                self.svc.mark_report_submitted(self.report.id)
        self.assertEqual(self.svc.history.list(), [])
        self.assertEqual(len(self.svc.get_expense_report_groups()), 1)

    def test_legacy_pending_reports_recovered_before_expired_cleanup(self):
        soft_delete_report(self.root, self.report.id)
        self.expire()
        self.svc.purge_expired()
        snapshot = self.svc.history.list()[0]
        self.assertTrue(snapshot["recovered"])
        self.assertEqual(snapshot["expenses"][0]["amount"], "89.40")
        self.assertEqual(len(snapshot["receipts"]), 2)
        self.assertFalse(self.receipt.exists())
        self.svc.purge_expired()
        self.assertEqual(len(self.svc.history.list()), 1)

    def test_legacy_missing_receipt_is_flagged_and_migration_is_idempotent(self):
        soft_delete_report(self.root, self.report.id)
        self.receipt.unlink()
        self.svc.preserve_pending_history()
        self.svc.preserve_pending_history()
        reports = self.svc.history.list()
        self.assertEqual(len(reports), 1)
        receipt = next(r for r in reports[0]["receipts"] if r["filename"] == "receipt.png")
        self.assertTrue(receipt["missing"])
        with self.assertRaisesRegex(FileNotFoundError, "unavailable"):
            self.svc.history.receipt_path(reports[0]["id"], receipt["id"])

    def test_only_confirmed_manual_entries_and_oracle_amount_are_archived(self):
        store = ManualExpenseStore(self.root)
        entered = store.save(
            kind="mileage", transaction_date="2026-10-12", description="Client visit",
            miles="10", report_id=self.report.id,
        )
        store.save(
            kind="cash", transaction_date="2026-10-12", description="Not entered",
            amount="5", merchant="Parking", expense_type="Parking", report_id=self.report.id,
        )
        self.svc._save_submission_state({
            "report_id": self.report.id, "completed": True,
            "result": {"manual_expenses": {
                "entered": [entered.id], "oracle_amounts": {entered.id: "5.00"}, "warnings": [],
            }},
        })
        result = self.svc.mark_report_submitted(self.report.id)
        report = self.svc.history.get(result["history_id"])
        self.assertEqual(len(report["expenses"]), 2)
        mileage = report["expenses"][1]
        self.assertEqual(mileage["oracle_amount"], "5.00")
        self.assertEqual(mileage["miles"], "10")

    def test_estimate_credits_assisted_lines_and_report_once_when_marked_submitted(self):
        atomic_write_json(self.svc._settings_path(), {
            "legacy_url": "https://oracle.example.test", "approver": "Manager",
            "portal_expense_types": ["Hotel"],
        })
        line_ids = ["one", "not-filled", "manual-match"]
        save_expense_lines_cache(self.root, [
            {"line_id": key, "merchant_name": key, "amount": "42.00"} for key in line_ids
        ])
        self.svc.assign_transactions_to_report(line_ids, self.report.id)
        save_receipt_line_matches(self.root, {
            key: {
                "best_receipt": str(self.receipt), "confidence": 0.95, "suggested_expense_type": "Hotel",
                "auto_matched": key != "manual-match",
            } for key in line_ids
        })
        self.svc.approve_matches(line_ids)
        submitter = Mock(_cdp_http_url=None, scraped_expense_type_options=[])
        submitter.submit.return_value = {
            "card_expense_details": {key: {"expense_type": "Hotel"} for key in ("one", "manual-match")},
        }
        with patch("browser.submitter.ReportSubmitter", return_value=submitter):
            self.svc.run_submission(self.report.id)
        self.assertEqual(self.svc.get_dashboard_impact().minutes_all_time, 0)

        # Preparing a second report must not erase the first report's credit.
        self.svc._save_submission_state({"completed": True, "report_id": "another-report"})
        with patch("web.service.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 1, 15, 12, tzinfo=timezone.utc)
            self.svc.mark_report_submitted(self.report.id, keep_documents=True)
            self.svc.restore_report(self.report.id)
            clock.now.return_value = datetime(2026, 2, 15, 12, tzinfo=timezone.utc)
            self.svc.mark_report_submitted(self.report.id, keep_documents=True)

        restarted = ExpenseService(self.root)
        with patch("web.service.date", wraps=date) as calendar:
            calendar.today.return_value = date(2026, 1, 31)
            january = restarted.get_dashboard_impact()
            calendar.today.return_value = date(2026, 2, 1)
            february = restarted.get_dashboard_impact()
        self.assertEqual((january.minutes_this_month, january.minutes_all_time), (25, 25))
        self.assertEqual((february.minutes_this_month, february.minutes_all_time), (0, 25))

    def test_estimate_excludes_unassisted_and_recovered_reports(self):
        for report_id, recovered in (("unassisted", False), ("recovered", True)):
            self.svc.history.create({
                "report_id": report_id,
                "submitted_at": datetime.now(timezone.utc).isoformat(),
                "recovered": recovered,
                "receipts": [],
                "expenses": [{"kind": "credit_card", "id": report_id, "match": {
                    "auto_matched": True,
                    "autofilled_for_report": report_id if recovered else "other-report",
                }}],
            })
        impact = self.svc.get_dashboard_impact()
        self.assertEqual((impact.minutes_this_month, impact.minutes_all_time), (0, 0))

    def test_opted_in_usage_sends_only_the_projection_before_each_new_report(self):
        self.svc.save_settings(oracle_url="https://oracle.example.test", approver="Manager")
        self.svc.save_settings(portal_expense_types=["Hotel"])
        card_lines, _ = load_expense_lines_cache(self.root)
        save_expense_lines_cache(self.root, [*card_lines, {"line_id": "two", "merchant_name": "Cafe"}])
        second = self.svc.create_expense_report_group("Second")
        self.svc.assign_transactions_to_report(["two"], second.id)
        matches = load_receipt_line_matches(self.root)
        matches["one"]["auto_matched"] = True
        matches["two"] = {"reason": "Marked as receipt missing by user.", "suggested_expense_type": "Hotel"}
        save_receipt_line_matches(self.root, matches)

        events = []

        def report_usage(url, *, json, **kwargs):
            events.append(json)
            return httpx.Response(204)

        def submit(*args, **kwargs):
            events.append("Oracle")
            return {}

        submitter = Mock(_cdp_http_url=None, scraped_expense_type_options=[])
        submitter.submit.side_effect = submit
        with (
            patch.dict(os.environ, EXPENSE_AUTOMATOR_IMPACT_URL="https://impact.example.test/api/impact/v1"),
            patch("web.usage_reporting.httpx.post", side_effect=report_usage),
            patch("browser.submitter.ReportSubmitter", return_value=submitter),
        ):
            self.svc.run_submission(self.report.id)
            self.svc.save_settings(share_anonymous_usage=True)
            self.svc.run_submission(self.report.id)
            restarted = ExpenseService(self.root)
            restarted.run_submission(self.report.id)
            restarted.save_settings(share_anonymous_usage=False)
            restarted.run_submission(second.id)
            restarted.save_settings(share_anonymous_usage=True)
            restarted.run_submission(second.id)

        self.assertEqual(events, [
            "Oracle",
            {"first_use": True, "estimated_minutes": 25}, "Oracle",
            "Oracle",
            "Oracle",
            {"first_use": False, "estimated_minutes": 0}, "Oracle",
        ])

    def test_usage_failures_and_unsafe_destinations_do_not_interrupt_oracle(self):
        self.svc.save_settings(oracle_url="https://oracle.example.test", approver="Manager")
        self.svc.save_settings(portal_expense_types=["Hotel"], share_anonymous_usage=True)
        submitter = Mock(_cdp_http_url=None, scraped_expense_type_options=[])
        submitter.submit.side_effect = lambda *args, **kwargs: {}
        with (
            patch("web.usage_reporting.httpx.post", side_effect=httpx.ReadTimeout("no response")) as post,
            patch("web.usage_reporting.activity_log.emit") as log,
            patch("browser.submitter.ReportSubmitter", return_value=submitter),
        ):
            for url in (
                "", "https://public.up.railway.app/api/impact/v1",
                "http://impact.example.test/api/impact/v1",
                "https://impact.example.test/api/impact/v1?report=ignored",
            ):
                with patch.dict(os.environ, EXPENSE_AUTOMATOR_IMPACT_URL=url):
                    self.svc.run_submission(self.report.id)
            post.assert_not_called()

            with patch.dict(os.environ, EXPENSE_AUTOMATOR_IMPACT_URL="https://impact.example.test/api/impact/v1"):
                with self.assertRaisesRegex(RuntimeError, "Report not found"):
                    self.svc.run_submission("missing-report")
                post.assert_not_called()
                self.svc.run_submission(self.report.id)
                self.svc.run_submission(self.report.id)

            post.assert_called_once()
            self.assertEqual(submitter.submit.call_count, 6)
            self.assertIn("Oracle submission will continue", log.call_args.args[1])

    def test_invalid_ids_and_corrupt_history_fail_explicitly_without_overwrite(self):
        for invalid in ("../outside", "", "not-an-id"):
            with self.assertRaisesRegex(ValueError, "not found"):
                self.svc.history.get(invalid)
        result = self.svc.mark_report_submitted(self.report.id)
        path = self.svc.history.root / result["history_id"] / "report.json"
        path.write_text("{bad", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            ReportHistoryStore(self.root).list()
        self.assertEqual(path.read_text(), "{bad")


if __name__ == "__main__":
    unittest.main()
