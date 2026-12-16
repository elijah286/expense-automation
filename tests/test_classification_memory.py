"""Independent fictional sellers, purchases, and mixed-merchant regressions."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from expense_lines_cache import (
    load_receipt_line_matches, save_analyses_snapshot, save_expense_lines_cache, save_receipt_line_matches,
)
from matching.receipt_details import document_details, suggest_receipt_details
from matching.purchase_history import PurchaseHistory, vendor_key
from persistence.atomic_json import atomic_write_json
from receipt_ai import ReceiptAIConfig
from web.service import ExpenseService

OPTIONS = ["Hotel", "Meals", "Transportation", "Parking", "Miscellaneous Travel", "Training", "Office Supplies"]
LOCAL = ReceiptAIConfig("fixture", "", mode="local")


def charge(number, amount="32.50", merchant="Clover Hotel"):
    return dict(line_id=str(number), merchant_name=merchant, transaction_date=f"2025-04-{number:02}",
                amount=amount, currency="GBP")


class VendorMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.svc = ExpenseService(self.root)
        atomic_write_json(self.svc._settings_path(), {"portal_expense_types": OPTIONS})
        self.lines = [charge(1, "310"), charge(2), charge(3), charge(4, "310")]
        save_expense_lines_cache(self.root, self.lines)

    def test_mixed_vendor_blocks_stale_alias_and_price_alone_but_honors_defaults(self):
        atomic_write_json(self.root / "vendor_expense_types.json", {"vendors": {"clover hotel": "Hotel"}})
        self.svc.update_transaction_details("1", expense_type="Hotel")
        self.svc.update_transaction_details("2", expense_type="Meals")
        self.svc.mark_receipt_missing("3")
        self.svc.mark_receipt_missing("4")
        rows = self.svc.get_transactions()
        self.assertEqual([t.expense_type for t in rows], ["Hotel", "Meals", "", ""])
        self.assertIn("several", rows[2].category_reason)
        vendor, = self.svc.vendor_summary()
        self.assertEqual((vendor["count"], vendor["consistency"], vendor["category"]), (2, 50, "Mixed"))
        with self.assertRaises(ValueError):
            self.svc.edit_vendor_memory(vendor["key"], default="Invented")
        self.svc.edit_vendor_memory(vendor["key"], default="Meals")
        self.assertEqual([r.expense_type for r in ExpenseService(self.root).get_transactions()],
                         ["Hotel", "Meals", "Meals", "Meals"])
        self.svc.edit_vendor_memory(vendor["key"], default="")
        self.assertFalse(self.svc.get_transactions()[2].expense_type)

    def test_cleanup_rebuild_forget_and_relearn_without_rewriting_reports(self):
        rid = self.svc.create_expense_report_group("Spring").id
        self.svc.assign_transactions_to_report(["1"], rid)
        self.svc.mark_receipt_missing("1")
        self.svc.update_transaction_details("1", expense_type="Training", description="Private meeting notes")
        self.svc.mark_report_submitted(rid)
        original = self.svc.history.list()
        self.svc.delete_transactions(["1"])
        reopened = ExpenseService(self.root)
        vendor, = reopened.vendor_summary(rebuild=True)
        self.assertEqual(vendor["count"], 1)
        self.assertEqual(reopened.get_transactions()[0].expense_type, "Training")
        self.assertNotIn("Private meeting", reopened.vendor_memory.index.read_text())
        reopened.edit_vendor_memory(vendor["key"], purchase_id=vendor["purchases"][0]["id"], category="Parking")
        self.assertEqual(reopened.get_transactions()[0].expense_type, "Parking")
        reopened.edit_vendor_memory(vendor["key"], forget=True)
        self.assertEqual(reopened.vendor_summary(rebuild=True), [])
        self.assertEqual(reopened.history.list(), original)
        reopened.update_transaction_details("2", expense_type="Meals")
        self.assertEqual(reopened.vendor_summary()[0]["category"], "Meals")

    def test_correcting_the_same_charge_replaces_previous_vote_and_survives_deletion(self):
        self.svc.update_transaction_details("1", expense_type="Training")
        self.svc.update_transaction_details("1", expense_type="Parking")
        self.svc.delete_transactions(["1"])
        vendor, = ExpenseService(self.root).vendor_summary(rebuild=True)
        self.assertEqual(vendor["counts"], {"Parking": 1})

    def test_history_is_compact_local_only_and_excludes_the_current_charge(self):
        self.svc.update_transaction_details("1", expense_type="Hotel", description="Secret project")
        self.svc.update_transaction_details("2", expense_type="Meals")
        history = self.svc._purchase_history()
        self.assertEqual(len(history.context(self.lines[0], None, OPTIONS)), 1)
        scan = dict(purchase_facts=["Service charge"], vendor="Clover Hotel")
        model = {"expense_type": "Meals", "description": "Soup for lunch"}
        context = history.context(self.lines[2], scan, OPTIONS)
        with patch("local_receipts.read_receipt_details_locally", return_value=[model]) as read:
            suggest_receipt_details(self.lines[2], scan, OPTIONS, LOCAL, self.root, vendor_context=context,
                                    cancel_check=lambda: False, on_warning=self.fail)
        prompt = read.call_args.args[2]
        self.assertIn("vendor_history", prompt)
        self.assertIn('"minimum": 310.0', prompt)
        self.assertNotIn("Secret project", prompt)
        self.assertNotIn("2025-04-01", prompt)
        with patch("browser_automation.build_openai_client") as cloud:
            request = cloud.return_value.__enter__.return_value.responses.create
            request.return_value.output_text = json.dumps(model)
            suggest_receipt_details(self.lines[2], scan, OPTIONS, ReceiptAIConfig("fixture", "test"), self.root,
                                    vendor_context=context, cancel_check=lambda: False, on_warning=self.fail)
            self.assertNotIn("vendor_history", str(request.call_args))
            self.assertNotIn("310", str(request.call_args))

    def test_approved_link_and_repeated_automatic_guesses_never_become_confirmed_categories(self):
        report = dict(expenses=[dict(kind="credit_card", raw_line=line, expense_type="Training",
                                     match={"suggested_expense_type": "Training"},
                                     approval={"approved": True, "receipt_missing": True}) for line in self.lines])
        history = PurchaseHistory([], [], {}, {}, [report], options=OPTIONS)
        self.assertFalse(history.summary())
        self.assertFalse(history.suggest(charge(5), OPTIONS))
        report["expenses"][0]["match"] = {}
        history = PurchaseHistory([], [], {}, {}, [report], options=OPTIONS)
        self.assertEqual(history.summary()[0]["count"], 1)
        self.assertFalse(history.suggest(charge(5), OPTIONS))

    def test_duplicate_scan_and_active_link_count_once_and_clear_rebuilds(self):
        scan = dict(vendor="Juniper Grove", receipt_date="2025-03-01", currency="GBP", total_amount=9,
                    purchased_items=[dict(description="Flat white coffee", line_total=9)])
        scans = []
        for name in ("one.pdf", "duplicate.pdf"):
            path = self.root / name
            path.touch()
            scans.append(dict(scan, source_file=str(path)))
        save_analyses_snapshot(self.root, scans)
        vendor, = self.svc.vendor_summary()
        self.assertEqual(vendor["count"], 1)
        self.assertEqual(vendor["purchases"][0]["product"], "Coffee")
        self.assertEqual(vendor_key("SQ JUNIPER GROVE"), vendor["key"])
        self.assertNotEqual(vendor_key("Juniper Grove #44"), vendor["key"])
        save_analyses_snapshot(self.root, [])
        self.assertEqual(self.svc.vendor_summary(), [])

    def test_receipt_overrules_vendor_default_and_qwen_receives_relevant_evidence(self):
        self.svc.update_transaction_details("1", expense_type="Hotel")
        self.svc.edit_vendor_memory("clover hotel", default="Hotel")
        path = self.root / "dinner.jpg"
        path.touch()
        scan = dict(source_file=str(path), vendor="Clover Hotel", currency="GBP", total_amount=32.50,
                    purchased_items=[dict(description="Dinner", line_total=32.50)])
        save_analyses_snapshot(self.root, [scan])
        matches = {"2": {"best_receipt": str(path), "confidence": 0.94}}
        save_receipt_line_matches(self.root, matches)
        with patch("local_receipts.read_receipt_details_locally", return_value=[
            {"expense_type": "Meals", "description": "Dinner at Clover Hotel"},
        ]) as read:
            self.svc._suggest_matching_details([self.lines[1]], [scan], matches, LOCAL)
        self.assertIn("vendor_history", read.call_args.args[2])
        self.assertNotIn("Hotel", read.call_args.args[3]["properties"]["expense_type"]["enum"])
        self.assertEqual(load_receipt_line_matches(self.root)["2"]["suggested_expense_type"], "Meals")

    def test_legacy_type_can_be_forgotten_and_never_counts_as_a_purchase(self):
        legacy = self.root / "vendor_expense_types.json"
        atomic_write_json(legacy, {"vendors": {"clover hotel": "Training"}})
        row, = self.svc.vendor_summary()
        self.assertEqual(row["count"], 0)
        self.assertEqual(row["earlier"], ["Training"])
        self.svc.edit_vendor_memory(row["key"], forget=True)
        self.assertEqual(self.svc.vendor_summary(rebuild=True), [])
        self.assertNotEqual(self.svc.get_transactions()[0].expense_type, "Training")

    def test_generic_old_report_does_not_pollute_an_itemized_seller(self):
        scan = dict(vendor="Briar Vale", purchased_items=[dict(description="Cappuccino")])
        report = dict(expenses=[dict(kind="credit_card", raw_line=charge(1, merchant="SQ Briar Vale"),
                                     expense_type="Miscellaneous Supplies")])
        history = PurchaseHistory([scan], [], {}, {}, [report], options=OPTIONS + ["Miscellaneous Supplies"])
        self.assertEqual(history.suggest(charge(2, merchant="SQ Briar Vale"), OPTIONS)["suggested_expense_type"], "Meals")

    def test_price_cannot_reverse_receipt_facts_in_local_prompt(self):
        context = [dict(category="Hotel", minimum=250), dict(category="Meals", minimum=14)]
        for amount, facts, category in (("250", ["Restaurant dinner", "Main entrees"], "Meals"),
                                         ("14", ["Guest room", "Lodging tax"], "Hotel")):
            with patch("local_receipts.read_receipt_details_locally", return_value=[
                {"expense_type": None, "description": facts[0]},
            ]) as read:
                result = suggest_receipt_details(charge(3, amount), dict(purchase_facts=facts), OPTIONS,
                                                 LOCAL, self.root, vendor_context=context,
                                                 cancel_check=lambda: False, on_warning=self.fail)
                self.assertEqual(result["suggested_expense_type"], category)
                self.assertEqual(read.call_args.args[3]["properties"]["expense_type"]["enum"], [category, None])
                self.assertNotIn("Munich", read.call_args.args[2])

    def test_forget_covers_standalone_scan_behind_corrected_link(self):
        path = self.root / "breakfast.jpg"
        path.touch()
        scan = dict(source_file=str(path), vendor="Clover Hotel", receipt_date="2025-04-01",
                    currency="GBP", total_amount=310, purchased_items=[dict(description="Breakfast")])
        save_analyses_snapshot(self.root, [scan])
        self.svc.set_manual_match("1", str(path))
        self.svc.update_transaction_details("1", expense_type="Hotel")
        row, = self.svc.vendor_summary()
        self.assertEqual(row["counts"], {"Hotel": 1})
        self.svc.edit_vendor_memory(row["key"], forget=True)
        self.assertEqual(self.svc.vendor_summary(rebuild=True), [])
        self.assertEqual(self.svc.get_transactions()[0].expense_type, "Hotel")

    def test_same_day_equal_charges_can_have_distinct_corrections(self):
        save_expense_lines_cache(self.root, [charge(1), dict(charge(1), line_id="2"), charge(3)])
        self.svc.update_transaction_details("1", expense_type="Hotel")
        self.svc.update_transaction_details("2", expense_type="Meals")
        self.assertEqual(self.svc.vendor_summary()[0]["counts"], {"Meals": 1, "Hotel": 1})
        self.assertFalse(self.svc.get_transactions()[-1].expense_type)

    def test_cached_reads_skip_rebuild_and_corrupt_index_is_recoverable(self):
        self.svc.update_transaction_details("1", expense_type="Hotel")
        expected = self.svc.vendor_summary()
        with patch("persistence.vendor_memory.observations", side_effect=AssertionError):
            self.assertEqual(ExpenseService(self.root).vendor_summary(), expected)
        self.svc.vendor_memory.index.write_text("not json")
        self.assertEqual(self.svc.vendor_summary(), expected)
        with patch("persistence.vendor_memory.atomic_write_json", side_effect=OSError("read only")):
            self.svc.vendor_memory.index.unlink()
            self.assertEqual(self.svc.vendor_summary(), expected)

    def test_hotel_in_item_name_is_a_venue_for_dining(self):
        for item, expected in (("Dinner at the hotel restaurant", "Meals"),
                               ("Lakefront Resort cafe cappuccino", "Meals"),
                               ("Hotel room rate including dinner", "Hotel")):
            receipt = dict(structured_text=True, purchased_items=[dict(description=item, line_total=25)])
            result = document_details(charge(3), receipt, OPTIONS, True, {"clover hotel": "Hotel"})
            self.assertEqual(result["suggested_expense_type"], expected)
