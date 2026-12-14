"""One original can explain two identical charge rows without proving a seller alias."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from expense_lines_cache import (
    load_analyses_snapshot, load_approved_matches, save_analyses_snapshot,
    save_approved_matches, save_expense_lines_cache, save_receipt_line_matches,
)
from local_receipts import _equal_payment_hint
from matching.payments import receipt_reservations
from matching.pipeline import approved_merchant_aliases
from receipt_ai import ReceiptAIConfig
from web.service import ExpenseService, ReceiptAlreadyLinked
from web.activity_log import ActivityLog

FOLIO = """Oak River Lodge
Information Folio
Arrival 09-09-24
Departure 2024-09-11
Cargos/Charges Abonos/Credits
09-09-24
02_Visa XXXX1111 120.50
09-09-24. 02_Visa XXXX1111 120.50
09-09-24 Renta Habitacion 100.00
09-09-24 IVA 15% 15.00
09-09-24 ISH 5.5% 5.50
10-09-24 Renta Habitacion 100.00
10-09-24 IVA 15% 15.00
10-09-24 ISH 5.5% 5.50
$ 241.00 $ 241.00
Total Cargos(CAD) Total Abonos(CAD)
Balance/Saldo(CAD) 0.00"""
LINE = dict(merchant_name="LAKESHORE INN GROUP", transaction_date="09-Sep-2024", amount="120.50 CAD")
SCAN = dict(vendor="Oak River Lodge", total_amount=241, currency="CAD", currency_inferred=True,
            receipt_date="2024-09-11", date_basis="hotel_bill", date_source="transcription_unverified")
OFFLINE = ReceiptAIConfig("", "")


class PaymentPairs(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.svc = ExpenseService(self.root)
        self.path = str(self.root / "account.jpg")
        Image.new("RGB", (36, 24), "white").save(self.path)
        self.lines = [dict(LINE, line_id=k) for k in ("z", "a")]
        self.doc = dict(SCAN, source_file=self.path)
        save_analyses_snapshot(self.root, [self.doc])
        save_expense_lines_cache(self.root, self.lines)
        self.report = self.svc.create_expense_report_group("Field trip").id
        self.svc.assign_transactions_to_report(["a", "z"], self.report)
        self.enterContext(patch.object(self.svc, "_load_settings_raw",
                                       return_value={"portal_expense_types": ["Hotel", "Meals", "Parking"],
                                                     "legacy_url": "https://portal.example.test", "approver": "Manager"}))
        self.enterContext(patch("local_receipts.supports_purchase_date_recovery", return_value=True))
        self.ocr = self.enterContext(patch("local_receipts.read_receipt_text", return_value=FOLIO))

    def rescan(self, *ids):
        return self.svc.rescan_lines_for_match(list(ids) or ["a", "z"], ai=OFFLINE)

    def test_match_two_rows_and_require_explicit_approval_before_handoff(self):
        summary = self.svc.run_full_matching_pipeline(report_id=self.report, line_ids=["a", "z"], ai=OFFLINE)
        self.assertEqual(summary["deterministic_updated"], 2)
        queue = self.svc.get_match_review_queue()
        self.assertEqual(len(queue), 2)
        for item in queue:
            self.assertEqual(item.transaction.match_status, "low")
            self.assertEqual(item.receipt.source_file, self.path)
            self.assertEqual(item.transaction.expense_type, "Hotel")
            self.assertIn("120.50", item.transaction.match_reason)
            self.assertIn("2024-09-09", item.transaction.match_reason)
            self.assertFalse(item.transaction.approved)
            self.assertFalse(item.transaction.auto_match_eligible)
        self.assertEqual(
            self.svc.run_full_matching_pipeline(report_id=self.report, line_ids=["a", "z"], ai=OFFLINE)["total"], 0,
        )
        self.assertCountEqual(self.svc.get_receipts()[0].matched_line_ids, ["a", "z"])
        self.assertEqual(self.svc.approve_all_high_confidence(), 0)
        report = self.svc.get_report_readiness(self.report)
        self.assertEqual((report.matched, report.with_receipt, report.approved, report.submittable_lines), (2, 2, 0, 0))
        self.assertFalse(report.no_receipt_line_ids)
        self.assertIn("Approve", report.attention_items[0].issue)
        self.assertIn("error", self.svc.prepare_report_for_submission(self.report))
        self.assertIn("error", self.svc.prepare_report_for_submission(""))
        self.assertFalse(load_approved_matches(self.root))
        shown = dict.fromkeys(("z", "a"), self.path)
        self.assertEqual(self.svc.approve_matches(list(shown), displayed_receipts=shown), 2)
        self.assertTrue(self.svc.get_report_readiness(self.report).ready)
        for scope in (self.report, ""):
            with self.subTest(scope=scope), patch("browser.submitter.ReportSubmitter") as factory:
                self.assertEqual(self.svc.prepare_report_for_submission(scope)["ready_total"], 2)
                submitter = factory.return_value
                submitter._cdp_http_url = "http://127.0.0.1:12345"
                submitter.scraped_expense_type_options = []
                submitter.submit.return_value = {"submitted": False}
                self.svc.run_submission(scope)
                payload = submitter.submit.call_args.args[1].lines
                self.assertCountEqual([row.line_id for row in payload], ["a", "z"])
                self.assertTrue(all(row.amount == "120.50 CAD" and row.receipt_path == self.path for row in payload))
        approvals = load_approved_matches(self.root)
        self.assertEqual(len({a["receipt_payment"] for a in approvals.values()}), 2)
        scans = load_analyses_snapshot(self.root)
        self.assertEqual(len(receipt_reservations(scans, approvals, {})[self.path]), 2)
        self.assertFalse(approved_merchant_aliases(self.lines, scans, approvals))
        self.svc.unapprove_matches(["a"])
        self.assertFalse(self.svc.get_report_readiness(self.report).ready)
        self.svc.prepare_report_for_submission(self.report)
        self.assertEqual(set(load_approved_matches(self.root)), {"z"})

    def test_old_hint_and_sequential_approval_survive_rescan_and_reordering(self):
        save_analyses_snapshot(self.root, [dict(self.doc, equal_payment_hint={"currency": "CAD", "amount": 120.5})])
        self.rescan()
        self.ocr.assert_called_once()
        self.assertEqual(self.svc.approve_matches(["z"]), 1)
        save_expense_lines_cache(self.root, self.lines[::-1])
        self.rescan()
        self.assertEqual([t.matched_receipt for t in self.svc.get_transactions()], [self.path] * 2)
        self.assertEqual(self.svc.approve_matches(["a"], displayed_receipts={"a": self.path}), 1)
        self.assertEqual(len({a["receipt_payment"] for a in load_approved_matches(self.root).values()}), 2)
        self.ocr.assert_called_once()

    def test_same_amount_cash_draft_does_not_claim_a_verified_card_payment(self):
        cash = self.svc.manual_expenses.save(
            kind="cash", transaction_date="2024-09-09", merchant=LINE["merchant_name"], expense_type="Hotel",
            amount="120.50", currency="CAD", exchange_rate="0.75", description="Cash lodging", report_id=self.report,
        )
        self.rescan("a", "z", cash.matching_id)
        rows = {row.line_id: row for row in self.svc.get_transactions(include_manual=True)}
        self.assertEqual([rows[lid].matched_receipt for lid in ("a", "z")], [self.path] * 2)
        self.assertFalse(rows[cash.matching_id].matched_receipt)
        self.assertNotIn(self.path, rows[cash.matching_id].review_receipts)
        with self.assertRaisesRegex(ValueError, "separate card payments"):
            self.svc.set_manual_match(cash.matching_id, self.path, allow_shared=True)
        self.assertEqual(self.svc.approve_matches(["a", "z"]), 2)
        self.assertEqual(len({approval["receipt_payment"] for approval in load_approved_matches(self.root).values()}), 2)

    def test_one_line_alone_or_rows_in_separate_reports_cannot_claim_a_pair(self):
        self.rescan("a")
        self.assertFalse(any(t.matched_receipt for t in self.svc.get_transactions()))
        self.svc.assign_transactions_to_report(["a"], None)
        self.rescan()
        self.assertFalse(any(t.matched_receipt for t in self.svc.get_transactions()))
        self.svc.assign_transactions_to_report(["a"], self.report)
        self.rescan()
        self.assertTrue(all(t.matched_receipt for t in self.svc.get_transactions()))
        self.svc.reject_match("a")
        self.rescan()
        self.assertFalse(any(t.matched_receipt for t in self.svc.get_transactions()))
        self.assertFalse(load_approved_matches(self.root))

    def test_weak_or_conflicting_print_cannot_be_promoted(self):
        for text in (
            FOLIO.replace("02_Visa", "Room", 1), FOLIO.replace("1111", "2222", 1),
            FOLIO.replace("09-09-24.", "10-09-24."), FOLIO.replace("5.50", "5.51", 1),
            FOLIO.replace("10-09-24", "09-09-24"), FOLIO.replace("CAD", "USD", 1),
            FOLIO.replace("241.00", "242.00", 1), FOLIO.replace("Departure", "Estimate"),
            FOLIO.replace("120.50", "120.40", 1), FOLIO.replace("CAD) 0.00", "CAD) 0.01"),
            FOLIO.replace("Balance/Saldo(CAD) 0.00", "S 1.00\nBalance/Saldo(CAD)"),
            FOLIO.replace("120.50", "€120.50"), FOLIO.replace("02_Visa", "Authorization 02_Visa"), FOLIO.replace("Total Abonos", "Total Cargos"),
        ):
            with self.subTest(text=text):
                doc = self.doc.copy()
                _equal_payment_hint(doc, text)
                self.assertFalse(doc.get("verified_pair"))

    def test_conflicts_even_outside_selected_rows_disable_both_links(self):
        self.rescan()
        self.assertTrue(all(t.matched_receipt for t in self.svc.get_transactions()))
        for lines in (
            self.lines + [dict(LINE, line_id="third")],
            self.lines + [dict(LINE, line_id="full", amount="241 CAD")],
            [self.lines[0], dict(self.lines[1], merchant_name="Other Inn")],
            [self.lines[0], dict(self.lines[1], transaction_date="10-Sep-2024")],
            [self.lines[0], dict(self.lines[1], amount="120.50 USD")],
            [self.lines[0], dict(self.lines[1], amount="(120.50) CAD")],
            [self.lines[0], dict(self.lines[1], expense_type_override="Meals")],
            [dict(line, merchant_name="New Bakery") for line in self.lines],
        ):
            with self.subTest(lines=lines):
                save_expense_lines_cache(self.root, lines)
                self.assertFalse(any(t.matched_receipt for t in self.svc.get_transactions()))
                self.assertEqual(self.svc.approve_matches(["a"], displayed_receipts={"a": self.path}), 0)
        save_expense_lines_cache(self.root, self.lines)
        second = self.root / "other.jpg"
        second.touch()
        verified, = load_analyses_snapshot(self.root)
        for total in (241.0, 120.5):
            save_analyses_snapshot(self.root, [verified, dict(self.doc, source_file=str(second), total_amount=total)])
            self.assertFalse(any(t.matched_receipt for t in self.svc.get_transactions()))
        save_analyses_snapshot(self.root, [verified])
        save_approved_matches(self.root, {"external": {"source_file": self.path, "approved": True}})
        self.assertFalse(any(t.matched_receipt for t in self.svc.get_transactions()))

    def test_different_service_different_layout_same_rule(self):
        self.ocr.return_value = """Orchard Deck
2025-02-19 Mastercard 2222 18.75
2025-02-19 Mastercard 2222 18.75
2025-02-18 Parking 16.00
2025-02-18 Local tax 2.75
2025-02-19 Parking 16.00
2025-02-19 Local tax 2.75
Total Charges (EUR) 37.50
Total Payments (EUR) 37.50
Balance (EUR) 0.00"""
        doc = dict(self.doc, vendor="Orchard Deck", currency="EUR", total_amount=37.5,
                   receipt_date="2025-02-19", date_basis="", currency_inferred=False)
        lines = [dict(line, merchant_name="WESTBANK PARKING", amount="18.75 EUR", transaction_date="19-Feb-2025")
                 for line in self.lines]
        save_expense_lines_cache(self.root, lines)
        save_analyses_snapshot(self.root, [doc])
        log = []
        result = self.svc.rescan_lines_for_match(["z", "a"], on_status=log.append, ai=OFFLINE)
        self.assertEqual(result["deterministic_updated"], 2)
        self.assertIn("Rescan complete", log[-1])
        self.assertIn("split payment", log[-1])
        self.assertNotIn("no qualifying", log[-1])
        for row in self.svc.get_transactions():
            self.assertEqual((row.match_status, row.expense_type, row.approved), ("low", "Parking", False))
        self.svc.mark_receipt_missing("a")
        self.assertFalse(any(row.matched_receipt for row in self.svc.get_transactions()))

    def test_copies_use_one_pair_and_another_line_cannot_reuse_a_payment(self):
        other = self.root / "reprint.jpg"
        other.write_bytes(Path(self.path).read_bytes())
        original = dict(self.doc, document_text_hash="identical")
        copy = dict(original, source_file=str(other))
        save_analyses_snapshot(self.root, [copy, original])
        self.rescan()
        self.assertEqual(self.svc.approve_matches(["z", "a"]), 2)
        used = receipt_reservations(load_analyses_snapshot(self.root), load_approved_matches(self.root), {})
        self.assertEqual(used[str(other)], used[self.path])
        self.assertEqual(len(used[self.path]), 2)
        save_expense_lines_cache(self.root, self.lines + [dict(LINE, line_id="third")])
        self.rescan("third")
        self.assertFalse(next(t for t in self.svc.get_transactions() if t.line_id == "third").matched_receipt)
        with self.assertRaises(ValueError):
            self.svc.set_manual_match("third", str(other), allow_shared=True)
        self.assertEqual(set(load_approved_matches(self.root)), {"a", "z"})

    def test_partial_report_preserves_the_pending_pair(self):
        save_expense_lines_cache(self.root, self.lines + [dict(LINE, line_id="other", amount="19 CAD",
                                                              expense_type_override="Hotel")])
        self.svc.assign_transactions_to_report(["other"], self.report)
        self.svc.mark_receipt_missing("other")
        self.rescan()
        result = self.svc.prepare_report_for_submission(self.report)
        self.assertEqual(result["ready_total"], 1)
        self.assertEqual(result["approved"], 0)
        self.assertEqual(result["skipped_missing_receipt"], 0)
        self.assertEqual(result["skipped_pending_payments"], 2)
        self.assertFalse(load_approved_matches(self.root))

    def test_manual_picker_preserves_the_separate_payment_workflow(self):
        doc = self.doc.copy()
        _equal_payment_hint(doc, FOLIO)
        save_analyses_snapshot(self.root, [doc])
        self.svc.set_manual_match("a", self.path)
        with self.assertRaises(ReceiptAlreadyLinked):
            self.svc.set_manual_match("z", self.path)
        self.svc.set_manual_match("z", self.path, allow_shared=True)
        self.assertEqual(len({a["receipt_payment"] for a in load_approved_matches(self.root).values()}), 2)
        self.svc.unapprove_matches(["z"])
        self.assertEqual(self.svc.approve_all_high_confidence(), 0)
        self.assertFalse(self.svc.get_report_readiness(self.report).ready)

    def test_prior_approval_on_another_receipt_wins(self):
        other = self.root / "approved.jpg"
        other.touch()
        save_analyses_snapshot(self.root, [self.doc, dict(self.doc, source_file=str(other), total_amount=120.5)])
        self.svc.set_manual_match("a", str(other))
        self.rescan()
        rows = {t.line_id: t for t in self.svc.get_transactions()}
        self.assertTrue(rows["a"].approved)
        self.assertEqual(rows["a"].matched_receipt, str(other))
        self.assertNotEqual(rows["z"].matched_receipt, self.path)

    def test_rescan_with_orphan_approval_and_unrelated_seller_suggestions(self):
        other = self.root / "bakery.jpg"
        other.touch()
        alternate = dict(source_file=str(other), vendor="Lakeshore Bakery", total_amount=14.20,
                         currency="", currency_symbol="$", receipt_date="2024-09-10")
        saved = dict(self.doc, equal_payment_hint={"currency": "CAD", "amount": 120.5})
        save_analyses_snapshot(self.root, [saved, alternate])
        result = dict(decision="review", best_receipt=None, confidence=0, review_receipts=[str(other)],
                      review_receipt_scores={str(other): 38})
        prior = {
            "a": {"best_receipt": None, "confidence": .34, "reason": "Approved from the displayed receipt suggestion."},
            "z": {"decision": "review", "best_receipt": None, "review_receipts": [self.path],
                  "suggestion_scores": {self.path: 77}, "suggestion_details": {
                      "source_file": self.path, "suggested_expense_type": "Hotel", "rich_description": "Room and tax",
                  }},
        }
        for selected in (["a", "z"], ["a"]):
            with self.subTest(selected=selected):
                save_receipt_line_matches(self.root, prior)
                save_approved_matches(self.root, {"a": {"source_file": str(other), "approved": True}})
                events = ActivityLog()
                with (patch("web.activity_log.activity_log", events),
                      patch.object(events, "set_progress", wraps=events.set_progress) as progress,
                      patch("receipt_matching.match_one_expense_line_to_receipts", return_value=result) as scorer,
                      patch("web.service.suggest_receipt_details", return_value={
                          "suggested_expense_type": "Hotel", "rich_description": "Room and tax",
                      })):
                    summary = self.svc.rescan_lines_for_match(selected, ai=ReceiptAIConfig("", "", mode="local"))
                self.assertCountEqual([c.kwargs["line"]["line_id"] for c in scorer.call_args_list], selected)
                self.assertEqual(summary["deterministic_updated"], len(selected))
                labels = [c.args[1] for c in progress.call_args_list if "transactions checked" in c.args[1]]
                self.assertIn(f"0/{len(selected)} transactions checked", labels)
                self.assertEqual(labels[-1], f"{len(selected)}/{len(selected)} transactions checked")
                self.assertFalse(load_approved_matches(self.root))
                for row in self.svc.get_transactions():
                    self.assertEqual((row.matched_receipt, row.approved, row.match_status), (self.path, False, "low"))
                    self.assertEqual(row.rich_description, "Room and tax")
                # A real competing payment must continue to block shared links.
                for change in (dict(total_amount=120.5), dict(total_amount=None), dict(card_charged_amount=120.5)):
                    save_analyses_snapshot(self.root, [load_analyses_snapshot(self.root)[0], dict(alternate, **change)])
                    self.assertFalse(any(t.matched_receipt for t in self.svc.get_transactions()))
                save_analyses_snapshot(self.root, [saved, alternate])
