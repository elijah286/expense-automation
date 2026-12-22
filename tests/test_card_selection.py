"""Exercise Step 2 against synthetic Oracle pages without contacting the portal."""
from dataclasses import replace
import unittest
from unittest.mock import Mock

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from browser.manual_entry import ManualSubmissionLine
from browser.reliability import OracleOperationCancelled
from browser.submitter import ReportSubmitter, SubmissionLine, SubmissionPayload


def charge(n):
    return SubmissionLine(str(n), "Cafe", "2026-12-09", str(n), "USD", "Meals",
                          page_index=n // 10, row_index=n % 10 + 1)


class OracleCardSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.submitter = ReportSubmitter()
        self.submitter.browser_page = self.page
        self.submitter._wait_for_oracle_page_stable = Mock()
        self.submitter.wait_for_step2_credit_card_transactions = Mock()

    def table(self, amounts, checked=()):
        self.page.set_content("""
          <h1>Credit Card Transactions</h1><div id="cards"></div>
          <button onclick="throw Error('unexpected wizard advance')">Next</button>
          <script>
            var amounts, selected, changes = [];
            function show(start) {
              const end = Math.min(start+10, amounts.length);
              cards.innerHTML = `<select><option>${start+1} - ${end} of ${amounts.length}</option></select>
                ${start ? '<a href="#" onclick="show('+(start-10)+');return false">Previous 10</a>' : ''}
                ${end < amounts.length ? '<a href="#" onclick="show('+end+');return false">Next 10</a>' : ''}
                <table><tr><th><input type="checkbox" onclick="throw Error('header')"></th>
                <th>Transaction Date</th><th>Transaction Amount</th><th>Merchant Name</th>
                <th>Billed Amount (USD)</th></tr>` +
                amounts.slice(start, end).map((amt,i) => `<tr>
                  <td><input type="checkbox" ${selected[start+i] ? 'checked' : ''}
                    onchange="selected[${start+i}] = this.checked; changes.push(${start+i})"></td>
                  <td>09-Dec-2026</td><td>${amt}</td><td>CAFE</td><td>1.00</td></tr>`).join('') +
                '</table>';
            }
          </script>
        """)
        self.page.evaluate("""([values, checked]) => {
            amounts = values; selected = values.map((_,i) => checked.includes(i)); show(0);
        }""", [amounts, list(checked)])

    def test_automatic_45_of_48_across_46_rows_limits_details_and_attachments(self):
        self.table([f"{n}.00 USD" for n in range(45, 0, -1)] + ["50.17 USD"], checked=[45])
        lines = [charge(n) for n in range(1, 49)]

        confirm = Mock(return_value=False)
        messages = []
        self.submitter._on_status = messages.append
        payload = SubmissionPayload("Draft", "Manager", lines, confirm_partial=confirm)
        s = self.submitter
        for method in ("_wizard_any_frame_on_step", "wait_for_wizard_next_enabled_and_click",
                       "_wait_for_step3_business_expenses", "_step3_mark_receipt_missing_lines",
                       "_step3_advance_with_error_recovery", "_wait_for_step6_attachments",
                       "_attach_receipts_step6", "click_save_button_wizard_in_any_frame"):
            setattr(s, method, Mock(return_value=True))
        s._apply_expense_types_step3 = Mock(return_value=({}, {}))
        result = {}
        s._execute_wizard_steps(2, "Draft", payload, result)
        confirm.assert_not_called()
        log = "\n".join(messages)
        self.assertIn("45 of 48 requested", log)
        self.assertIn("Skipping 3 unavailable", log)
        self.assertIn("48 USD", log)
        self.assertEqual(result["transactions_selected"], 45)
        self.assertEqual(result["transactions_deselected"], 1)
        self.assertEqual(result["excluded_card_line_ids"], ["46", "47", "48"])
        self.assertEqual(self.page.evaluate("selected"), [True] * 45 + [False])
        self.assertEqual(len(lines), 48)
        s._apply_expense_types_step3.assert_called_once_with(lines[:45])
        s._attach_receipts_step6.assert_called_once_with(lines[:45])

    def test_updating_selects_new_charges_without_clearing_saved_rows(self):
        self.table(["1 USD", "2 USD", "3 USD", "4 USD"], checked=[0, 2])
        payload = SubmissionPayload("Withdrawn report", "Manager", [charge(1), charge(2)])
        result = {"is_update": True}
        self.submitter._select_step2(payload, result)
        self.assertEqual(self.page.evaluate("selected"), [True, True, True, False])
        self.assertEqual(self.page.evaluate("changes"), [1])

    def test_manual_only_clears_defaults_only_on_a_new_draft(self):
        payload = SubmissionPayload("Cash only", "Manager", manual_only=True, manual_lines=[
            ManualSubmissionLine("cash", "cash", "2026-12-09", "Workshop parking", amount="5.00"),
        ])
        self.table(["1 USD", "2 USD", "3 USD"], checked=[0, 2])
        with self.assertRaisesRegex(PlaywrightError, "contains card charges"):
            self.submitter._select_step2(payload, {"is_update": True})
        self.assertEqual(self.page.evaluate("changes"), [])

        summary = {}
        self.submitter._select_step2(payload, summary)
        self.assertEqual(self.page.evaluate("selected"), [False, False, False])
        self.assertEqual(summary["transactions_selected"], 0)
        self.assertEqual(summary["transactions_deselected"], 2)

    def test_unavailable_charges_do_not_require_a_callback_for_named_reports(self):
        self.table(["1 USD", "3 USD"])
        payload = SubmissionPayload("Conference", "Manager", [charge(1), charge(2)])
        result = {}
        self.submitter._select_step2(payload, result)
        self.assertEqual(result["excluded_card_line_ids"], ["2"])
        self.assertEqual(payload.lines, [charge(1)])
        self.assertEqual(self.page.evaluate("selected"), [True, False])

    def test_ambiguous_duplicates_still_require_review(self):
        self.table(["1 USD", "2 USD", "2 USD"])
        payload = SubmissionPayload("Draft", "Manager", [charge(1), charge(2)])
        with self.assertRaisesRegex(RuntimeError, "1 of 2 requested"):
            self.submitter._select_step2(payload, {})
        payload.confirm_partial = Mock(return_value=False)
        with self.assertRaises(OracleOperationCancelled):
            self.submitter._select_step2(payload, {})
        self.assertEqual(self.page.evaluate("changes"), [])
        self.assertEqual(len(payload.lines), 2)

    def test_old_locator_never_substitutes_a_refund_other_currency_or_near_amount(self):
        self.table(["(1.00) USD", "1.00 MXN", "1.01 USD"])
        confirm = Mock(return_value=True)
        payload = SubmissionPayload("Draft", "Manager", [charge(1)], confirm_partial=confirm)
        with self.assertRaisesRegex(RuntimeError, "0 of 1 requested"):
            self.submitter._select_step2(payload, {})
        confirm.assert_not_called()
        self.assertEqual(self.page.evaluate("changes"), [])

    def test_duplicate_counts_and_details_must_agree(self):
        pair = [charge(1), replace(charge(1), line_id="other")]
        for amounts, lines in ((["1 USD"], pair), (["1 USD"] * 2, pair[:1]),
                               (["1 USD"] * 2, [pair[0], replace(pair[1], receipt_path="other.pdf")])):
            self.table(amounts)
            with self.assertRaisesRegex(RuntimeError, "Cannot distinguish"):
                self.submitter._select_step2(SubmissionPayload("Draft", "Manager", lines), {})
            self.assertEqual(self.page.evaluate("changes"), [])
        self.submitter._select_step2(SubmissionPayload("Draft", "Manager", pair), {})
        self.assertEqual(self.page.evaluate("selected"), [True, True])

    def test_incomplete_scan_never_offers_partial_selection(self):
        self.table(["1 USD"] * 11)
        self.submitter.click_expense_table_pagination_next_in_any_frame = Mock(return_value=False)
        confirm = Mock(return_value=True)
        with self.assertRaisesRegex(RuntimeError, "did not advance"):
            self.submitter._select_step2(SubmissionPayload("Draft", "Manager", [charge(1)], confirm_partial=confirm), {})
        self.assertEqual(self.page.evaluate("changes"), [])
        confirm.assert_not_called()

    def test_changed_table_after_scan_stops_without_shrinking_retry(self):
        self.table(["1 USD"])

        def change_on_second_pass(message):
            if "applying the verified" in message:
                self.page.evaluate("amounts[0] = '2 USD'; show(0)")

        self.submitter._on_status = change_on_second_pass
        payload = SubmissionPayload("Draft", "Manager", [charge(1), charge(2)])
        result = {}
        with self.assertRaisesRegex(RuntimeError, "changed the transaction list"):
            self.submitter._select_step2(payload, result)
        self.assertEqual(payload.lines, [charge(1), charge(2)])
        self.assertEqual(result, {})
        self.assertEqual(self.page.evaluate("changes"), [])
