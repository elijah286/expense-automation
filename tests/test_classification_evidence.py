"""Fictional charges where the product and the billing name tell different stories."""
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from classification.service import compatible_expense_types, item_expense_type
from expense_lines_cache import (
    load_receipt_line_matches, save_analyses_snapshot, save_approved_matches,
    save_expense_lines_cache, save_receipt_line_matches,
)
from matching.receipt_details import suggest_receipt_details
from persistence.atomic_json import atomic_write_json
from receipt_ai import ReceiptAIConfig
from web.service import ExpenseService

OPTIONS = ["Airfare", "Meals", "Meals:Guests", "Hotel", "Miscellaneous Supplies", "Miscellaneous Travel"]
AI = ReceiptAIConfig("fixture", "", mode="local")
FLIGHT = {"merchant_name": "XY INFLT 123456789", "amount": "11.50 EUR", "line_id": "new"}
WIFI = {"description": "In-flight Wi-Fi pass for full flight (654321012)", "line_total": 11.5}


class PurchaseEvidenceTests(TestCase):
    def test_itemized_scans_separate_service_from_setting(self):
        for product, category, phrase in (
            (WIFI["description"], "Miscellaneous Travel", "Wi-Fi"),
            ("Onboard internet access for flight", "Miscellaneous Travel", "Wi-Fi"),
            ("Room and breakfast rate", "Hotel", "breakfast"),
            ("Room with breakfast included", "Hotel", "breakfast"),
        ):
            receipt = {"purchased_items": [{"description": product, "line_total": 10},
                                           {"description": "Taxes", "line_total": 1.5}]}
            with self.subTest(product), patch("local_receipts.read_receipt_details_locally") as model:
                details = suggest_receipt_details(FLIGHT, receipt, OPTIONS, AI, Path("."),
                                                  cancel_check=lambda: False, on_warning=self.fail)
                self.assertEqual(details["suggested_expense_type"], category)
                self.assertIn(phrase, details["rich_description"])
                self.assertNotIn("654321012", details["rich_description"])
                model.assert_not_called()

    def test_use_exact_options_and_avoid_incidental_wifi(self):
        self.assertEqual(item_expense_type([WIFI], OPTIONS + ["Internet Access"]), "Internet Access")
        self.assertEqual(item_expense_type([WIFI], OPTIONS + ["Wi-Fi"]), "Wi-Fi")
        self.assertNotIn("Airfare", compatible_expense_types([WIFI], OPTIONS))
        self.assertEqual(item_expense_type([dict(description="Flight ticket with free Wi-Fi")], OPTIONS), "Airfare")
        self.assertEqual(item_expense_type([WIFI, dict(description="Flight ticket", line_total=95)], OPTIONS), "Airfare")
        self.assertEqual(item_expense_type([dict(description="Breakfast buffet")], OPTIONS), "Meals")
        self.assertFalse(item_expense_type([WIFI], ["Airfare", "Miscellaneous Supplies"]))
        self.assertFalse(item_expense_type([dict(description="Wi-Fi router")], OPTIONS))

    def test_split_purchase_does_not_borrow_the_other_service(self):
        ticket = dict(description="Flight ticket", line_total=90)
        receipt = dict(structured_text=True, total_amount=101.5, currency="EUR",
                       card_payments=[11.5, 90], purchased_items=[ticket, WIFI])
        details = suggest_receipt_details(dict(FLIGHT, amount="90 EUR"), receipt, OPTIONS, AI, Path("."),
                                          cancel_check=lambda: False, on_warning=self.fail)
        self.assertEqual(details, {"suggested_expense_type": "Airfare", "rich_description": "Flight ticket"})


class MissingReceiptTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.service = ExpenseService(self.root)
        atomic_write_json(self.service._settings_path(), {"portal_expense_types": OPTIONS})
        self.cafe = {"merchant_name": "SQ Orchid Grove", "line_id": "cafe", "amount": "19.10 EUR"}
        self.old = dict(FLIGHT, line_id="old", merchant_name="XY INFLT 222333444")
        self.lines = [self.cafe, FLIGHT, self.old]
        save_expense_lines_cache(self.root, self.lines)
        atomic_write_json(self.root / "vendor_expense_types.json", {
            row["merchant_name"]: "Miscellaneous Supplies" for row in self.lines
        })
        self.scans = []
        for vendor, product in (("Orchid Grove", dict(description="Iced latte", line_total=4)), ("Sky Bird", WIFI)):
            path = self.root / (vendor + ".pdf")
            path.touch()
            self.scans.append(dict(vendor=vendor, source_file=str(path), purchased_items=[product],
                                   total_amount=product["line_total"], currency="EUR"))
        save_analyses_snapshot(self.root, self.scans)
        source = self.scans[1]["source_file"]
        save_receipt_line_matches(self.root, {"old": {"best_receipt": source, "confidence": 0.94}, "cafe": {
            "suggested_expense_type": "Miscellaneous Supplies"}})
        save_approved_matches(self.root, {"old": {"approved": True, "source_file": source}})

    def test_missing_uses_category_clues_without_copying_another_receipt(self):
        for lid in ("new", "cafe"):
            self.service.mark_receipt_missing(lid)
        rows = {row.line_id: row for row in self.service.get_transactions()}
        self.assertEqual(rows["cafe"].expense_type, "Meals")
        self.assertIn("Orchid Grove", rows["cafe"].rich_description)
        self.assertNotIn("latte", rows["cafe"].rich_description)
        self.assertEqual(rows["new"].expense_type, "Miscellaneous Travel")
        self.assertEqual(rows["new"].rich_description, "Likely inflight Wi-Fi")
        for lid in ("new", "cafe"):
            self.assertTrue(rows[lid].receipt_missing)
            self.assertFalse(rows[lid].matched_receipt)
        self.service.update_transaction_details("new", expense_type="Meals")
        row = next(r for r in self.service.get_transactions() if r.line_id == "new")
        self.assertFalse(row.rich_description)
        self.service.update_transaction_details("new", expense_type="Meals", description="Onboard sandwich")
        self.service.suggest_expense_details_for_lines(["new"], ai=AI)
        row = next(r for r in self.service.get_transactions() if r.line_id == "new")
        self.assertEqual((row.expense_type, row.rich_description), ("Meals", "Onboard sandwich"))

    def test_no_hint_from_different_price_currency_or_unapproved_purchase(self):
        for amount in ("18 EUR", "11.50 USD", "11.50 EUR"):
            if amount == "11.50 EUR":
                save_approved_matches(self.root, {})
            save_expense_lines_cache(self.root, [dict(FLIGHT, amount=amount), self.old])
            self.service.mark_receipt_missing("new")
            row = load_receipt_line_matches(self.root)["new"]
            self.assertEqual(row.get("suggested_expense_type"), "Miscellaneous Travel")
            self.assertNotIn("inferred_description", row)
            self.service.unmark_receipt_missing("new")

    def test_conflicting_purchases_and_discarded_receipts_do_not_supply_a_meal(self):
        save_analyses_snapshot(self.root, [*self.scans, dict(self.scans[1], vendor="Orchid Grove")])
        self.service.mark_receipt_missing("cafe")
        self.assertNotEqual(load_receipt_line_matches(self.root)["cafe"].get("suggested_expense_type"), "Meals")
        save_receipt_line_matches(self.root, {"cafe": {"best_receipt": self.scans[0]["source_file"], "confidence": 0.94}})
        save_analyses_snapshot(self.root, self.scans)
        self.service.mark_receipt_missing("cafe")
        self.assertNotEqual(load_receipt_line_matches(self.root)["cafe"].get("suggested_expense_type"), "Meals")

    def test_auto_match_hints_survive_mark_missing_and_draft_handoff(self):
        atomic_write_json(self.service._settings_path(), {
            "portal_expense_types": OPTIONS, "legacy_url": "https://oracle.example.test", "approver": "Manager",
        })
        rid = self.service.create_expense_report_group("Conference").id
        self.service.assign_transactions_to_report(["new", "cafe"], rid)
        matches = load_receipt_line_matches(self.root)
        matches["new"] = {"decision": "no_match", "reason": "No match"}
        save_receipt_line_matches(self.root, matches)
        with patch("web.service.suggest_receipt_details") as model:
            self.service._suggest_matching_details(self.lines[:2], self.scans, matches, AI)
            model.assert_not_called()
        for row in self.service.get_transactions():
            if row.line_id != "old":
                self.assertFalse(row.receipt_missing)
                self.assertTrue(row.rich_description)
                self.service.mark_receipt_missing(row.line_id)
        self.assertEqual(self.service.prepare_report_for_submission(rid)["ready_total"], 2)
        with patch("browser.submitter.ReportSubmitter") as factory:
            submitter = factory.return_value
            submitter._cdp_http_url = "http://127.0.0.1:12345"
            submitter.scraped_expense_type_options = []
            submitter.submit.return_value = {"submitted": False}
            self.service.run_submission(rid)
            lines = {r.line_id: r for r in submitter.submit.call_args.args[1].lines}
        self.assertEqual((lines["cafe"].expense_type, lines["cafe"].description), ("Meals", "Meal at Orchid Grove"))
        self.assertEqual((lines["new"].expense_type, lines["new"].description),
                         ("Miscellaneous Travel", "Likely inflight Wi-Fi"))
        self.assertTrue(all(row.receipt_missing and not row.receipt_path for row in lines.values()))

    def test_archived_approval_is_evidence_only_for_the_same_purchase_pattern(self):
        from matching.purchase_history import PurchaseHistory

        path = self.scans[1]["source_file"]
        expense = {"kind": "credit_card", "raw_line": self.old, "match": {"best_receipt": path},
                   "approval": {"approved": True, "source_file": path}}
        report = {"expenses": [expense], "receipts": [{"source_file": path, "analysis": self.scans[1]}]}
        history = PurchaseHistory([], [], {}, {}, [report])
        self.assertEqual(history.suggest(FLIGHT, OPTIONS + ["Wi-Fi"])["suggested_expense_type"], "Wi-Fi")
        self.assertFalse(history.suggest(dict(FLIGHT, merchant_name="YY INFLT 123456789"), OPTIONS))
        self.assertFalse(PurchaseHistory([], [], {}, {}, [dict(report, recovered=True)]).suggest(FLIGHT, OPTIONS))
        food = dict(self.scans[1], purchased_items=[{"description": "Sandwich", "line_total": 11.5}])
        conflict = dict(report, receipts=[{"source_file": path, "analysis": food}])
        self.assertFalse(PurchaseHistory([], [], {}, {}, [report, conflict]).suggest(FLIGHT, OPTIONS))
