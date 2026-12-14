"""Matching, Submit and Oracle must use the same receipt, type and description."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from expense_lines_cache import (
    load_approved_matches, load_receipt_line_matches, save_analyses_snapshot,
    save_approved_matches, save_expense_lines_cache, save_receipt_line_matches,
)
from persistence.atomic_json import atomic_write_json
from receipt_ai import ReceiptAIConfig
from web.service import ExpenseService, ReceiptAlreadyLinked


class ReportReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.service = ExpenseService(self.root)
        self.rid = self.service.create_expense_report_group("Travel").id
        self.transport = "Transportation (Gas,Parking,Cabs& Other)"
        atomic_write_json(self.service._settings_path(), {
            "legacy_url": "https://oracle.example.test", "approver": "Manager",
            "portal_expense_types": [self.transport, "Meals", "Hotel"],
        })
        self.line = {"line_id": "one", "merchant_name": "Players Restaurant", "transaction_date": "2026-09-10",
                     "currency": "USD", "amount": "5.00 USD"}
        photo = self.root / "meal.jpg"
        photo.touch()
        self.path = str(photo)
        self.scan = {"source_file": self.path, "vendor": "Hotel Dining", "receipt_date": "2026-09-10",
                     "currency": "USD", "total_amount": 5.00}
        self.preview = {
            "decision": "review", "reason": "Check seller", "review_receipts": [self.path],
            "suggestion_scores": {self.path: 66},
            "suggestion_details": {"source_file": self.path, "suggested_expense_type": "Meals",
                                   "rich_description": "Coffee and toast at the hotel"},
        }
        save_expense_lines_cache(self.root, [self.line])
        self.service.assign_transactions_to_report(["one"], self.rid)
        save_analyses_snapshot(self.root, [self.scan])
        save_receipt_line_matches(self.root, {"one": self.preview})

    def test_matching_and_submission_use_same_details_without_an_extra_step(self):
        ride = dict(self.line, line_id="ride", merchant_name="UBER TRIP", amount="(30.00) USD")
        save_expense_lines_cache(self.root, [self.line, ride])
        self.service.assign_transactions_to_report(["ride"], self.rid)
        save_receipt_line_matches(self.root, {
            "one": self.preview, "ride": {"reason": "Marked as receipt missing by user."},
        })
        rows = {row.line_id: row for row in self.service.get_transactions()}
        self.assertEqual((rows["one"].matched_receipt, rows["one"].expense_type), (self.path, "Meals"))
        self.assertEqual(rows["one"].rich_description, "Coffee and toast at the hotel")
        self.assertEqual(rows["ride"].expense_type, self.transport)
        state = self.service.get_report_readiness(self.rid)
        self.assertTrue(state.ready)
        self.assertEqual((state.with_receipt, state.receipt_missing_marked, state.classified), (1, 1, 2))
        self.assertFalse(load_approved_matches(self.root))
        self.assertFalse(load_receipt_line_matches(self.root)["one"].get("best_receipt"))
        self.assertEqual(self.service.prepare_report_for_submission(self.rid)["ready_total"], 2)
        self.assertEqual(set(load_approved_matches(self.root)), {"one"})
        with patch("browser.submitter.ReportSubmitter") as factory:
            submitter = factory.return_value
            submitter._cdp_http_url = "http://127.0.0.1:12345"
            submitter.scraped_expense_type_options = []
            submitter.submit.return_value = {"submitted": False}
            self.service.run_submission(self.rid)
            lines = {r.line_id: r for r in submitter.submit.call_args.args[1].lines}
        self.assertEqual(lines["one"].receipt_path, self.path)
        self.assertEqual(lines["one"].expense_type, "Meals")
        self.assertEqual(lines["one"].description, "Coffee and toast at the hotel")
        self.assertFalse(lines["one"].receipt_missing)
        self.assertTrue(lines["ride"].receipt_missing)
        self.assertEqual(lines["ride"].expense_type, self.transport)

    def test_approval_in_matching_saves_the_displayed_original_and_rejection_clears_it(self):
        save_analyses_snapshot(self.root, [{**self.scan, "currency": "", "currency_symbol": "$"}])
        self.assertEqual(self.service.approve_matches(["one"]), 1)
        self.assertEqual(load_approved_matches(self.root)["one"]["source_file"], self.path)
        self.assertEqual(load_receipt_line_matches(self.root)["one"]["suggested_expense_type"], "Meals")
        self.service.reject_match("one")
        self.assertFalse(self.service.get_report_readiness(self.rid).ready)
        save_receipt_line_matches(self.root, {"one": self.preview})
        self.assertFalse(self.service.get_report_readiness(self.rid).ready)

    def test_explicit_bulk_approval_keeps_the_displayed_receipt_and_skips_stale_or_missing_rows(self):
        missing = dict(self.line, line_id="missing")
        save_expense_lines_cache(self.root, [self.line, missing])
        fallback = str(self.root / "alternate.jpg")
        Path(fallback).touch()
        preview = {**self.preview, "review_receipts": [self.path, fallback],
                   "suggestion_scores": {self.path: 66, fallback: 61}}
        save_receipt_line_matches(self.root, {
            "one": preview,
            "missing": {"reason": "Marked as receipt missing by user."},
        })
        save_analyses_snapshot(self.root, [
            {**self.scan, "total_amount": 40.24},
            {**self.scan, "source_file": fallback},
        ])

        self.assertEqual(self.service.approve_matches(["one"]), 0)
        shown = {"one": self.path}
        self.assertEqual(self.service.approve_matches(["one", "missing"], displayed_receipts=shown), 1)
        self.assertEqual(load_approved_matches(self.root), {"one": {"source_file": self.path, "approved": True}})
        self.assertEqual(load_receipt_line_matches(self.root)["one"]["rich_description"], "Coffee and toast at the hotel")

        self.service.unapprove_matches(["one"])
        save_receipt_line_matches(self.root, {"one": preview})
        Path(self.path).unlink()
        self.assertEqual(self.service.approve_matches(["one"], displayed_receipts=shown), 0)
        self.assertFalse(load_approved_matches(self.root))

    def test_recheck_excludes_conflicts_without_marking_them_missing(self):
        for change in ({"total_amount": 40.24}, {"currency": "EUR"}, {"transaction_canceled": True},
                       {"receipt_date": ""}, {"card_charge_conflict": True}, {"purchase_facts": ["Trip canceled"]}):
            with self.subTest(change=change):
                save_analyses_snapshot(self.root, [{**self.scan, **change}])
                state = self.service.get_report_readiness(self.rid)
                self.assertEqual(state.needs_fix_line_ids, ["one"])
                self.assertFalse(state.no_receipt_line_ids)
                self.assertNotIn("No receipt matched", state.attention_items[0].issue)
                self.assertEqual(self.service.approve_matches(["one"]), 0)
                self.assertIn("error", self.service.prepare_report_for_submission(self.rid))
        save_analyses_snapshot(self.root, [self.scan])
        self.assertTrue(self.service.get_report_readiness(self.rid).ready)
        Path(self.path).unlink()
        self.assertIn("error", self.service.prepare_report_for_submission(self.rid))
        self.assertFalse(load_approved_matches(self.root))

    def test_one_payment_cannot_be_automatically_assigned_to_two_charges(self):
        other = dict(self.line, line_id="other")
        save_expense_lines_cache(self.root, [self.line, other])
        save_receipt_line_matches(self.root, {"one": self.preview, "other": self.preview})
        self.assertIn("same payment", self.service.get_report_readiness(self.rid).attention_items[0].issue)
        save_expense_lines_cache(self.root, [self.line, dict(other, amount="69.00 USD")])
        self.assertTrue(self.service.get_report_readiness(self.rid).ready)
        save_approved_matches(self.root, {"other": {"source_file": self.path, "approved": True}})
        self.assertIn("already linked", self.service.get_report_readiness(self.rid).attention_items[0].issue)
        self.assertEqual(self.service.approve_matches(["one"], displayed_receipts={"one": self.path}), 0)
        self.assertEqual(set(load_approved_matches(self.root)), {"other"})

    def test_a_manual_choice_remains_authoritative_and_its_type_is_discarded_when_removed(self):
        save_analyses_snapshot(self.root, [dict(self.scan, total_amount=40.24)])
        self.service.set_manual_match("one", self.path)
        self.assertTrue(self.service.get_report_readiness(self.rid).ready)
        self.service.set_line_expense_type("one", "Hotel")
        self.service.mark_receipt_missing("one")
        row, = self.service.get_transactions()
        self.assertTrue(row.receipt_missing)
        self.assertEqual(row.expense_type, "Meals")
        self.assertFalse(load_approved_matches(self.root))

    def test_manual_link_warns_before_reusing_an_approved_receipt(self):
        save_expense_lines_cache(self.root, [self.line, dict(self.line, line_id="other", amount="500 MXN")])
        with self.assertRaisesRegex(ReceiptAlreadyLinked, "Players Restaurant"):
            self.service.set_manual_match("other", self.path)
        self.service.set_manual_match("one", self.path)
        with self.assertRaises(ReceiptAlreadyLinked):
            self.service.set_manual_match("other", self.path)
        self.assertEqual(set(load_approved_matches(self.root)), {"one"})
        self.service.set_manual_match("other", self.path, allow_shared=True)
        self.assertEqual(set(load_approved_matches(self.root)), {"one", "other"})

    def test_description_draft_for_manual_match_does_not_overwrite_saved_details(self):
        self.service.set_manual_match("one", self.path)
        self.assertEqual(load_receipt_line_matches(self.root)["one"]["rich_description"], "Coffee and toast at the hotel")
        self.service.update_transaction_details("one", description="My original", expense_type="Meals")
        before = load_receipt_line_matches(self.root), load_approved_matches(self.root)
        ai = ReceiptAIConfig("local", "", mode="local")
        def generate():
            return self.service.generate_match_description(
                "one", self.path, ai, cancel_check=lambda: False, on_warning=self.fail,
            )
        with (patch("local_receipts.read_receipt_text", return_value="Payment receipt"),
              patch("local_receipts.read_receipt_details_locally", side_effect=[
                  [{"expense_type": None, "description": None}],
                  [{"expense_type": None, "description": "Coffee and toast"}],
              ]) as reader):
            self.assertEqual(generate(), "Coffee and toast")
            self.assertEqual([call.args[0] for call in reader.call_args_list], [None, Path(self.path)])
        self.assertEqual(before, (load_receipt_line_matches(self.root), load_approved_matches(self.root)))
        row, = self.service.get_transactions()
        self.assertEqual((row.expense_type, row.rich_description), ("Meals", "My original"))
        with patch("web.service.suggest_receipt_details", return_value={}):
            with self.assertRaisesRegex(ValueError, "No description"):
                generate()
        self.service.reject_match("one")
        with patch("web.service.suggest_receipt_details") as stale:
            with self.assertRaisesRegex(ValueError, "linked receipt changed"):
                generate()
            stale.assert_not_called()

    def test_description_draft_uses_all_pages_of_a_manually_linked_ride_receipt(self):
        save_expense_lines_cache(self.root, [dict(self.line, merchant_name="Sample Transfers")])
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((72, 72), "Airport transfer\nPickup: Northport Airport")
            pdf.new_page().insert_text((72, 72), "Drop-off: Seaview Hotel\nPaid: USD 5.00")
            path = self.service.import_uploaded_content("airport-transfer.pdf", pdf.tobytes())
        self.assertIsNotNone(path)
        self.service.set_manual_match("one", path)
        before = load_receipt_line_matches(self.root), load_approved_matches(self.root)
        draft = "Ride from Northport Airport to Seaview Hotel"

        def local_reader(_app_dir, *, prompt, schema):
            page_descriptions = iter(("Airport pickup", "Ride to Seaview Hotel"))

            def read(picture, _cancelled):
                if picture is not None:
                    description = next(page_descriptions)
                else:
                    description = draft if "Northport Airport" in prompt and "Seaview Hotel" in prompt else None
                return {"expense_type": None, "description": description}

            return read

        warnings = []
        with patch("local_receipts.local_reader", side_effect=local_reader) as reader:
            result = self.service.generate_match_description(
                "one", path, ReceiptAIConfig("local", "", mode="local"),
                cancel_check=lambda: False, on_warning=warnings.append,
            )
        self.assertEqual(result, draft)
        self.assertFalse(warnings)
        reader.assert_called_once()
        self.assertEqual(before, (load_receipt_line_matches(self.root), load_approved_matches(self.root)))

    def test_vendor_estimates_preserve_missing_status_and_manual_corrections(self):
        save_analyses_snapshot(self.root, [])
        save_receipt_line_matches(self.root, {"one": {"reason": "Receipt missing."}})
        save_expense_lines_cache(self.root, [dict(self.line, merchant_name="CHARGEPOINT 8881234567")])
        ai = ReceiptAIConfig("fixture", "")
        for action in (lambda: self.service.run_full_matching_pipeline(ai=ai),
                       lambda: self.service.rescan_lines_for_match(["one"], ai=ai)):
            self.assertNotIn("error", action())
            row, = self.service.get_transactions()
            self.assertEqual(row.expense_type, self.transport)
            self.assertFalse(row.receipt_missing)
            self.assertEqual(self.service.get_report_readiness(self.rid).no_receipt_line_ids, ["one"])
        self.service.mark_receipt_missing("one")
        self.service.set_line_expense_type("one", "Hotel")
        self.assertTrue(self.service.get_report_readiness(self.rid).ready)
        self.assertEqual(self.service.prepare_report_for_submission(self.rid)["ready_total"], 1)
        self.assertEqual(load_receipt_line_matches(self.root)["one"]["suggested_expense_type"], "Hotel")
        with self.assertRaises(ValueError):
            self.service.set_line_expense_type("one", "Invalid portal type")

    def test_old_vendor_mapping_and_unknown_vendor_with_selected_model(self):
        save_analyses_snapshot(self.root, [])
        save_receipt_line_matches(self.root, {})
        save_expense_lines_cache(self.root, [dict(self.line, merchant_name="Vendor from history"),
                                            dict(self.line, merchant_name="New vendor", line_id="two")])
        atomic_write_json(self.root / "vendor_expense_types.json", {"vendors": {"Vendor from history": "Hotel"}})
        with patch("web.service.suggest_receipt_details", return_value={"suggested_expense_type": "Meals"}) as guess:
            self.service.run_full_matching_pipeline(ai=ReceiptAIConfig("fixture", "key"))
        guess.assert_called_once()
        self.assertIsNone(guess.call_args.args[1])
        self.assertEqual([t.expense_type for t in self.service.get_transactions()], ["Hotel", "Meals"])
