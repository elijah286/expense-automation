"""Step 4 integration tests against an isolated, dynamic Oracle-shaped DOM."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import pymupdf
from playwright.sync_api import sync_playwright

from browser.manual_entry import ManualCleanupError, ManualSubmissionLine, OracleManualEntry
from browser.reliability import OracleDraftNotVerified, OracleOperationCancelled
from browser.submitter import ReportSubmitter, SubmissionLine, SubmissionPayload
from expense_lines_cache import (
    load_expense_lines_cache, load_receipt_line_matches,
    save_approved_matches, save_expense_lines_cache, save_receipt_line_matches,
)
from web.manual_expenses import ManualExpenseStore
from web.service import ExpenseService


FIXTURE = r"""
<body>
<div>Step 4 of 6</div>
<a href="#" onclick="switchTab('cash');return false">Receipt-Based Expenses [0.00]</a>
<a href="#" onclick="switchTab('mileage');return false">Mileage Expenses [0.00]</a>
<button onclick="save()">Save</button>
<div id="region"></div>
<script>
let kind = 'cash', currencyVisible = false, failSave = false, failRemove = false, confirmRemove = false;
let saves = 0, adds = 0, calculations = 0, detailIndex = 0;
let failCalculation = false, dropMerchantOnSave = false;
const blank = () => ({date:'', description:'', amount:'', miles:'', expense_type:'', currency:'USD', unit:'MI', reimbursement:'', rate:'', merchant:'', exchange_rate:''});
const data = {cash:[blank(), blank()], mileage:[blank()]};
let saved = {cash:[], mileage:[]};
function capture() {
  for (const tr of document.querySelectorAll('#region tr[data-index]')) {
    const row = data[kind][Number(tr.dataset.index)];
    for (const el of tr.querySelectorAll('[data-field]')) row[el.dataset.field] = el.value;
  }
}
function switchTab(next) { capture(); kind=next; render(); }
function field(name, value) { return `<input data-field="${name}" value="${value}" maxlength="${name==='description'?240:80}">`; }
function select(name, value, options) {
  return `<select data-field="${name}">${options.map(([v,t]) => {
    const encoded = v ? v + '-session' : '';
    return `<option value="${encoded}" ${value===v || value===encoded?'selected':''}>${t}</option>`;
  }).join('')}</select>`;
}
function render() {
  const cash = kind==='cash';
  document.querySelector('#region').innerHTML = `
    <button onclick="capture();currencyVisible=true;render()">Show Receipt Currency</button>
    <button onclick="removeRows()">Remove</button>
    <a href="#" title="Add More Lines" onclick="capture();data[kind].push(blank());adds++;render();return false"><img alt="Add More Lines"></a>
    <table><tr><th><input type="checkbox" aria-label="Select all"></th><th>Line</th>
      <th>${cash?'Date':'Start Date'}</th>
      ${cash?'<th>Receipt Amount</th>':''}
      <th>Expense Type</th><th colheadertxt="Justification">Justification<span hidden>Sort internals</span></th>
      ${cash?(currencyVisible?'<th>Receipt Currency</th><th>Exchange Rate</th>':''):'<th>Unit of Measure</th><th>Trip Distance</th><th>Distance Rate</th>'}
      <th>Reimbursable Amount (USD)</th><th>Details</th></tr>
      ${data[kind].map((r,i) => `<tr data-index="${i}"><td><input type="checkbox"></td><td>${i+1}</td>
        <td>${field('date',r.date)}</td>
        ${cash?`<td>${field('amount',r.amount)}</td>`:''}
        <td>${cash?select('expense_type',r.expense_type,[['',''],['PARK','Parking'],['MEAL','Meals'],['TRANS','Transportation (Gas,Parking,Cabs& Other)']]):'Mileage - Business'}</td>
        <td>${field('description',r.description)}</td>
        ${cash?(currencyVisible?`<td>${select('currency',r.currency,[['USD','US Dollar (USD)'],['EUR','Euro (EUR)']])}</td><td>${field('exchange_rate',r.exchange_rate)}</td>`:''):
          `<td>${select('unit',r.unit,[['MI','Miles'],['KM','Kilometers']])}</td><td>${field('miles',r.miles)}</td><td>${r.rate}</td>`}
        <td>${r.reimbursement}</td><td><a href="#" onclick="openDetails(${i});return false"><img alt="Go to Enter Details for Expense page"></a></td></tr>`).join('')}
    </table>`;
}
function openDetails(index) { capture(); detailIndex=index; renderDetails(); }
function renderDetails() {
  const row = data[kind][detailIndex];
  document.querySelector('#region').innerHTML = `
    <textarea id="${kind==='cash'?'Justification':'DetailJust1'}">${row.description}</textarea>
    ${kind==='cash'?`<input title="Merchant Name" maxlength="80" value="${row.merchant}">`:
      `<button onclick="calculate()">Calculate Amount</button><span id="DistanceRate">${row.rate}</span>`}
    <button onclick="returnDetails()">Return</button>`;
}
function calculate() {
  calculations++;
  if (!failCalculation) {
    const row = data[kind][detailIndex];
    row.rate = '0.50';
    row.reimbursement = (Number(row.miles)*0.50).toFixed(2);
  }
  renderDetails();
}
function returnDetails() {
  if (kind==='cash') data[kind][detailIndex].merchant = document.querySelector('input[title="Merchant Name"]').value;
  render();
}
function removeRows() {
  if (failRemove) return;
  if (confirmRemove && !confirm('Remove selected expense lines?')) return;
  capture();
  const selected = Array.from(document.querySelectorAll('tr[data-index]'))
    .filter(tr => tr.querySelector('input[type=checkbox]').checked).map(tr => Number(tr.dataset.index));
  data[kind] = data[kind].filter((r,i) => !selected.includes(i));
  if (!data[kind].length) data[kind].push(blank());
  render();
}
function save() {
  capture(); saves++;
  if (failSave) { render(); return; }
  for (const r of data[kind]) {
    if (kind==='cash') r.reimbursement = r.date && r.description
      ? (Number(r.amount)*(r.currency.startsWith('USD')?1:Number(r.exchange_rate))).toFixed(2) : '';
    if (dropMerchantOnSave) r.merchant = '';
  }
  saved = JSON.parse(JSON.stringify(data));
  render();
}
render();
</script>
"""

CARD_FIXTURE = """
<table>
<tr><th>Line</th><th>Merchant</th><th>Receipt Date</th><th>Original Amount</th><th>Currency</th>
<th>Expense Type</th><th>Justification</th></tr>
<tr><td>1</td><td>Marriott</td><td>12-Jul-2026</td><td>45.50</td><td>EUR</td>
<td><select><option>Select</option><option>Corporate lodging</option><option>Employee meals</option></select></td>
<td><textarea maxlength="299"></textarea></td></tr>
<tr><td>2</td><td>Marriott</td><td>13-Jul-2026</td><td>45.50</td><td>EUR</td>
<td><select><option>Select</option><option>Corporate lodging</option><option>Employee meals</option></select></td>
<td><textarea maxlength="40"></textarea></td></tr>
</table>
"""


CASH = ManualSubmissionLine(
    id="cash-one", kind="cash", date="2026-07-12", description="Client parking",
    amount="12.50", currency="USD", merchant="City parking", expense_type="Parking",
)
MILEAGE = ManualSubmissionLine(
    id="mileage-one", kind="mileage", date="2026-07-13", description="Client visit", miles="10",
)


class ManualEntryBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.page.set_content(FIXTURE)
        self.status = []
        self.engine = OracleManualEntry(
            self.page, settle=lambda: None,
            save=lambda: (self.page.get_by_role("button", name="Save", exact=True).click() or True),
            status=self.status.append,
        )

    def report_submitter(self):
        submitter = ReportSubmitter()
        submitter.browser_page = self.page
        submitter._open_oracle_browser = Mock()
        submitter.wait_for_oracle_login = Mock()
        submitter._wait_for_oracle_page_stable = Mock()
        submitter._detach_playwright = Mock()
        submitter._execute_wizard_steps = Mock()
        return submitter

    def test_required_oracle_draft_opens_for_editing_without_creating_a_report(self):
        for purpose, update, editable in (
            ("Saved card report", "", True),
            ("Saved card report", "disabled", False),
            ("Unrelated report", "", False),
        ):
            with self.subTest(purpose=purpose, update=update):
                self.page.set_content(f"""
                    <button onclick="window.created = true">Create Expense Report</button>
                    <h2>Update Expense Reports</h2>
                    <table>
                        <tr><th>Purpose</th><th>Update</th></tr>
                        <tr><td>{purpose}</td>
                            <td><button {update} onclick="document.body.innerText = 'Step 2 of 6'">Update</button></td>
                        </tr>
                    </table>
                """)
                submitter = self.report_submitter()
                payload = SubmissionPayload("Saved card report", "Manager", require_existing_report=True)

                if editable:
                    result = submitter.submit("https://oracle.example.test", payload)
                    self.assertTrue(result["is_update"])
                    self.assertEqual(submitter._execute_wizard_steps.call_args.args[:2], (2, "Saved card report"))
                else:
                    with self.assertRaisesRegex(RuntimeError, "could not reopen.*Saved card report"):
                        submitter.submit("https://oracle.example.test", payload)
                    submitter._execute_wizard_steps.assert_not_called()
                self.assertFalse(self.page.evaluate("!!window.created"))

    def test_report_number_disambiguates_two_clipped_purposes_and_opens_the_withdrawn_draft(self):
        self.page.set_content("""
            <button onclick="window.created = true">Create Expense Report</button>
            <h2>Update Expense Reports</h2>
            <table>
                <tr>
                    <th colheadertxt="Report Number">Report Number <img alt="Sort"></th>
                    <th>Status</th><th>Purpose</th><th>Update</th>
                </tr>
                <tr><td><a href="#wrong">IE100</a></td><td>Saved</td><td>Expense Report 2026-...</td>
                    <td><button onclick="window.wrong = true">Update</button></td></tr>
                <tr><td><a href="#withdrawn">IE101</a></td><td>Withdrawn</td><td>Expense Report 2026-...</td>
                    <td><a href="#" onclick="document.body.innerText = 'Step 1 of 6'; return false">
                        <img alt="Go to Enter Expense Report: General Information page"></a></td></tr>
            </table>
        """)
        submitter = self.report_submitter()
        payload = SubmissionPayload("Expense Report 2026-12-10-original", "Manager", require_existing_report=True)
        with self.assertRaisesRegex(RuntimeError, "report number"):
            submitter.submit("https://oracle.example.test", payload)
        self.assertFalse(self.page.evaluate("!!window.created || !!window.wrong"))

        result = submitter.submit("https://oracle.example.test", replace(payload, oracle_report_number="IE101"))
        self.assertTrue(result["is_update"])
        self.assertEqual(result["oracle_report_number"], "IE101")
        self.assertEqual(submitter._execute_wizard_steps.call_args.args[0], 1)
        self.assertFalse(self.page.evaluate("!!window.created || !!window.wrong"))

    def test_single_clipped_withdrawn_draft_is_verified_in_the_wizard_before_editing(self):
        purpose = "Expense Report 2026-12-15-legacy"
        for saved_purpose in (purpose, "Expense Report 2026-12-15-unrelated"):
            with self.subTest(saved_purpose=saved_purpose):
                self.page.set_content(f"""
                    <button onclick="window.created = true">Create Expense Report</button>
                    <h2>Update Expense Reports</h2>
                    <table>
                        <tr><th>Report Number</th><th>Status</th><th>Purpose</th><th>Update</th></tr>
                        <tr><td><a href="#report">IE101</a></td><td>Withdrawn</td><td>Expense Report 2026-...</td>
                            <td><a href="#" onclick="document.body.replaceChildren(wizard.content.cloneNode(true)); return false">
                                <img alt="Go to Enter Expense Report: General Information page"></a></td></tr>
                    </table>
                    <template id="wizard">
                        <div>Step 1 of 6</div>
                        <label for="oraclePurpose">Purpose</label>
                        <input id="oraclePurpose" value="{saved_purpose}">
                    </template>
                """)
                submitter = self.report_submitter()
                payload = SubmissionPayload(purpose, "Manager", require_existing_report=True)
                if saved_purpose == purpose:
                    result = submitter.submit("https://oracle.example.test", payload)
                    self.assertTrue(result["is_update"])
                    self.assertEqual(result["oracle_report_number"], "IE101")
                    self.assertEqual(payload.oracle_report_number, "IE101")
                    self.assertEqual(submitter._execute_wizard_steps.call_args.args[:2], (1, purpose))
                else:
                    recover = Mock(return_value=False)
                    submitter._on_recovery = recover
                    with self.assertRaisesRegex(RuntimeError, "exact Oracle report number"):
                        submitter.submit("https://oracle.example.test", payload)
                    recover.assert_not_called()
                    self.assertFalse(payload.oracle_report_number)
                    submitter._execute_wizard_steps.assert_not_called()
                self.assertFalse(self.page.evaluate("!!window.created"))

    def test_wrong_clipped_draft_does_not_hide_the_previously_submitted_report(self):
        purpose = "Expense Report 2026-12-17-123456abcdef"
        for submitted_purpose in (purpose, "Expense Report 2026-12-..."):
            with self.subTest(submitted_purpose=submitted_purpose):
                self.page.set_content(f"""
                    <div id="view"></div>
                    <template id="reports">
                        <button onclick="actions.push('create'); view.textContent = 'Step 1 of 6'">
                            Create Expense Report
                        </button>
                        <table>
                            <tr><th>Report Number</th><th>Status</th><th>Purpose</th><th>Update</th></tr>
                            <tr><td>IE101</td><td>Withdrawn</td><td>Expense Report 2026-12-...</td>
                                <td><button onclick="actions.push('inspect'); show(wizard)">Update</button></td></tr>
                        </table>
                        <table>
                            <tr><th>Report Number</th><th>Report Status</th><th>Purpose</th></tr>
                            <tr><td>IE102</td><td>Submitted</td><td>{submitted_purpose}</td></tr>
                        </table>
                    </template>
                    <template id="wizard">
                        <a href="#" onclick="actions.push('home'); show(reports); return false">Expenses Home</a>
                        <div>Step 1 of 6</div>
                        <input name="Purpose" maxlength="240" value="Expense Report 2026-12-16">
                        <button onclick="actions.push('save')">Save</button>
                    </template>
                    <script>
                        window.actions = [];
                        function show(template) {{ view.replaceChildren(template.content.cloneNode(true)); }}
                        show(reports);
                    </script>
                """)
                submitter = self.report_submitter()
                submitter._on_recovery = Mock(return_value=False)
                payload = SubmissionPayload(
                    purpose, "Manager", require_existing_report=True, new_report_name="Expenses - 2026-12-18",
                )

                if submitted_purpose == purpose:
                    result = submitter.submit("https://oracle.example.test", payload)
                    self.assertFalse(result["is_update"])
                    self.assertEqual(submitter._execute_wizard_steps.call_args.args[:2], (1, payload.new_report_name))
                    self.assertEqual(self.page.evaluate("window.actions"), ["inspect", "home", "create"])
                else:
                    with self.assertRaisesRegex(RuntimeError, "exact Oracle report number"):
                        submitter.submit("https://oracle.example.test", payload)
                    submitter._execute_wizard_steps.assert_not_called()
                    self.assertEqual(self.page.evaluate("window.actions"), ["inspect", "home"])
                self.assertFalse(payload.oracle_report_number)
                submitter._on_recovery.assert_not_called()

    def test_draft_picker_lists_editable_reports_and_reopens_only_a_confirmed_current_selection(self):
        for action in ("select", "cancel", "stale"):
            with self.subTest(action=action):
                self.page.set_content("""
                    <button onclick="actions.push('create')">Create Expense Report</button>
                    <div id="drafts"></div>
                    <script>
                        window.actions = [];
                        window.stale = false;
                        function show(second) {
                            const title = second
                                ? '<span title="Expense Report 2026-12-17">Expense Report 2026-12-...</span>'
                                : 'Expense Report 2026-12-...';
                            const id = second ? 'IE102' : 'IE100';
                            drafts.innerHTML = `
                              <button onclick="show(${!second})">${second ? 'Previous' : 'Next'} 5</button>
                              <table>
                                  <tr><th>Report Number</th><th>Status</th><th>Report Date</th>
                                      <th>Total (USD)</th><th>Purpose</th><th>Update</th></tr>
                                  <tr><td>${id}</td><td>Withdrawn</td><td>17-Dec-2026</td><td>52.40</td><td>${title}</td>
                                      <td><button ${second && stale ? 'disabled' : ''}
                                          onclick="actions.push('${id}'); drafts.textContent = 'Step 1 of 6'">
                                          Update
                                      </button></td></tr>
                                  <tr><td>IE199</td><td>Saved</td><td>18-Dec-2026</td><td>12.40</td><td>Other trip</td>
                                      <td><button disabled>Update</button></td></tr>
                              </table>`;
                        }
                        show(false);
                    </script>
                """)
                submitter = self.report_submitter()

                def choose(review):
                    self.assertEqual(self.page.evaluate("window.actions"), [])
                    self.assertEqual([draft.number for draft in review.drafts], ["IE100", "IE102"])
                    last = review.drafts[-1]
                    self.assertEqual(last.purpose, "Expense Report 2026-12-17")
                    self.assertEqual(last.details, ("Status: Withdrawn", "Report Date: 17-Dec-2026", "Total (USD): 52.40"))
                    if action == "stale":
                        self.page.evaluate("() => { window.stale = true; show(true); }")
                    return None if action == "cancel" else last.number

                payload = SubmissionPayload(
                    "Expense Report 2026-12-17-123456abcdef", "Manager", require_existing_report=True,
                    choose_draft=choose,
                )
                if action == "select":
                    result = submitter.submit("https://oracle.example.test", payload)
                    self.assertTrue(result["is_update"])
                    self.assertEqual(payload.oracle_report_number, "IE102")
                    self.assertEqual(self.page.evaluate("window.actions"), ["IE102"])
                else:
                    error = OracleOperationCancelled if action == "cancel" else OracleDraftNotVerified
                    with self.assertRaises(error):
                        submitter.submit("https://oracle.example.test", payload)
                    submitter._execute_wizard_steps.assert_not_called()
                    self.assertFalse(payload.oracle_report_number)
                    self.assertEqual(self.page.evaluate("window.actions"), [])

    def test_fresh_draft_does_not_update_another_report_with_the_same_title(self):
        self.page.set_content("""
            <button onclick="document.body.innerText = 'Step 1 of 6'">Create Expense Report</button>
            <table><tr><th>Report Number</th><th>Purpose</th><th>Update</th></tr>
                <tr><td>IE101</td><td>Travel - 2026-12-16</td>
                    <td><button onclick="window.updated = true">Update</button></td></tr>
            </table>
        """)
        submitter = self.report_submitter()
        payload = SubmissionPayload("Travel - 2026-12-16", "Manager", find_existing_report=False)
        result = submitter.submit("https://oracle.example.test", payload)
        self.assertFalse(result["is_update"])
        self.assertFalse(self.page.evaluate("!!window.updated"))
        self.assertEqual(submitter._execute_wizard_steps.call_args.args[:2], (1, "Travel - 2026-12-16"))

    def test_purpose_field_must_retain_the_date_suffix(self):
        self.page.set_content("""
            <label for="purpose">Purpose</label>
            <input id="purpose" onblur="this.value = this.value.replace(/ - .*/, '')">
        """)
        submitter = self.report_submitter()
        self.assertFalse(submitter.fill_purpose_in_any_frame("Customer visits - 2026-12-16"))
        self.assertEqual(self.page.get_by_label("Purpose").input_value(), "Customer visits")

    def test_step1_enforces_the_live_purpose_limit_without_renaming_a_resumed_draft(self):
        for name, old_value, expected in (
            ("Tokyo \U0001f695 hotel - 2026-12-16", "", "Tokyo \U0001f695 - 2026-12-16"),
            ("Expense Report 2026-12-16-12345678", "Expense Report 2026-12-16-12345678",
             "Expense Report 2026-12-16-12345678"),
        ):
            with self.subTest(resuming=bool(old_value)):
                self.page.set_content(f"""
                    <div>Step 1 of 6</div>
                    <select><option>Travel</option></select>
                    <label for="purpose">Purpose</label>
                    <input id="purpose" maxlength="26" value="{old_value}">
                """)
                submitter = self.report_submitter()
                submitter._set_oracle_approver = Mock()
                submitter._save_and_advance_step1 = Mock()
                submitter.wait_for_step2_credit_card_transactions = Mock(side_effect=RuntimeError("Step 2 reached"))
                payload = SubmissionPayload(name, "Manager")
                summary = {"resumed_from_step": 1} if old_value else {}

                with self.assertRaisesRegex(RuntimeError, "Step 2 reached"):
                    ReportSubmitter._execute_wizard_steps(submitter, 1, name, payload, summary)

                submitter._save_and_advance_step1.assert_called_once()
                self.assertEqual(self.page.get_by_label("Purpose").input_value(), expected)
                self.assertEqual(payload.report_name, expected)

    def test_verified_submitted_report_allows_a_new_draft_but_not_unknown_status(self):
        for portal_status, can_create in (("Pending Manager Approval", True), ("Withdrawn", False)):
            with self.subTest(status=portal_status):
                self.page.set_content(f"""
                    <button onclick="window.created = true; document.body.innerText = 'Step 1 of 6'">
                        Create Expense Report
                    </button>
                    <div>
                        <button onclick="document.querySelector('#purpose').textContent = 'EA-Previous'; this.remove()">
                            Next 5
                        </button>
                        <table>
                            <tr><th>Report Number</th><th>Report Status</th><th>Purpose</th></tr>
                            <tr><td>IE100</td><td>{portal_status}</td><td id="purpose">Another report</td></tr>
                        </table>
                    </div>
                    <table><tr><th>Purpose</th><th>Update</th></tr></table>
                """)
                submitter = self.report_submitter()
                payload = SubmissionPayload(
                    "EA-Previous", "Manager", require_existing_report=True, new_report_name="EA-New",
                )
                if can_create:
                    result = submitter.submit("https://oracle.example.test", payload)
                    self.assertFalse(result["is_update"])
                    self.assertEqual(submitter._execute_wizard_steps.call_args.args[:2], (1, "EA-New"))
                else:
                    with self.assertRaisesRegex(RuntimeError, "could not reopen"):
                        submitter.submit("https://oracle.example.test", payload)
                    submitter._execute_wizard_steps.assert_not_called()
                self.assertEqual(self.page.evaluate("!!window.created"), can_create)
                self.page.evaluate("window.created = false")

    def test_matching_a_purpose_across_pages_never_chooses_between_duplicates(self):
        for second_purpose in ("Other trip", "Travel"):
            with self.subTest(second_purpose=second_purpose):
                self.page.set_content(f"""
                    <div id="reports"></div>
                    <script>
                      window.opened = false;
                      function show(second) {{
                        reports.innerHTML = `
                          <button onclick="show(${{!second}})">${{second ? 'Previous' : 'Next'}} 5</button>
                          <table><tr><th>Report Number</th><th>Purpose</th><th>Update</th></tr>
                          <tr><td>${{second ? 'IE102' : 'IE101'}}</td>
                            <td>${{second ? `{second_purpose}` : 'Travel'}}</td>
                            <td><button onclick="window.opened = true; document.body.innerText = 'Step 1 of 6'">
                              Update</button></td></tr>
                          </table>`;
                      }}
                      show(false);
                    </script>
                """)
                submitter = self.report_submitter()
                payload = SubmissionPayload("Travel", "Manager")
                if second_purpose == "Travel":
                    with self.assertRaisesRegex(RuntimeError, "exact Oracle report number"):
                        submitter.submit("https://oracle.example.test", payload)
                    self.assertFalse(self.page.evaluate("window.opened"))
                else:
                    self.assertTrue(submitter.submit("https://oracle.example.test", payload)["is_update"])
                    self.assertTrue(self.page.evaluate("window.opened"))

    def test_final_step_clicks_only_save_and_reports_missing_save(self):
        for save_label in ("Save", "Save and Submit"):
            with self.subTest(label=save_label):
                self.page.set_content(f"""
                    <div>Step 6 of 6</div>
                    <button onclick="window.actions.push('submit')">Submit</button>
                    <button onclick="window.actions.push('save')">{save_label}</button>
                    <script>window.actions = [];</script>
                """)
                submitter = self.report_submitter()
                submitter._attach_receipts_step6 = Mock(side_effect=lambda _: self.page.evaluate(
                    "() => { window.actions.push('attach'); return 1; }"
                ))
                execute = ReportSubmitter._execute_wizard_steps
                payload = SubmissionPayload("Travel", "Manager")
                summary = {"submitted": False}
                if save_label == "Save":
                    execute(submitter, 6, "Travel", payload, summary)
                    self.assertTrue(summary["saved"])
                    self.assertFalse(summary["submitted"])
                    self.assertEqual(self.page.evaluate("window.actions"), ["attach", "save"])
                else:
                    with self.assertRaisesRegex(RuntimeError, "Save"):
                        execute(submitter, 6, "Travel", payload, summary)
                    self.assertFalse(summary.get("saved"))
                    self.assertEqual(self.page.evaluate("window.actions"), ["attach"])

    def test_failed_save_does_not_claim_the_report_was_saved(self):
        self.page.set_content("""
            <div>Step 6 of 6</div>
            <button onclick="document.querySelector('#error').hidden = false">Save</button>
            <div id="error" hidden><h1>Error</h1><div role="alert">Save was rejected.</div></div>
        """)
        submitter = self.report_submitter()
        submitter._attach_receipts_step6 = Mock(return_value=0)
        summary = {}
        with self.assertRaisesRegex(RuntimeError, "Save was rejected"):
            ReportSubmitter._execute_wizard_steps(submitter, 6, "Travel", SubmissionPayload("Travel", "Manager"), summary)
        self.assertFalse(summary.get("saved"))

    def test_final_step_recognizes_oracle_confirmation_without_saving_or_submitting_again(self):
        for expected_number in ("", "IE101", "IE999"):
            with self.subTest(expected_number=expected_number):
                self.page.set_content("<div>Step 6 of 6</div>")
                submitter = self.report_submitter()
                submitter.click_save_button_wizard_in_any_frame = Mock(return_value=False)
                payload = SubmissionPayload("Travel", "Manager", oracle_report_number=expected_number)
                summary = {"saved": False, "submitted": False}

                def finish_attachments(_lines):
                    self.page.set_content("""
                        <h1>Confirmation</h1>
                        <p>Expense report number IE101 was previously submitted for approval.</p>
                    """)
                    return 2

                submitter._attach_receipts_step6 = Mock(side_effect=finish_attachments)
                if expected_number == "IE999":
                    with self.assertRaisesRegex(RuntimeError, "Could not click Save"):
                        ReportSubmitter._execute_wizard_steps(submitter, 6, "Travel", payload, summary)
                    self.assertFalse(summary["submitted"])
                    self.assertEqual(payload.oracle_report_number, "IE999")
                else:
                    ReportSubmitter._execute_wizard_steps(submitter, 6, "Travel", payload, summary)
                    submitter.click_save_button_wizard_in_any_frame.assert_not_called()
                    self.assertTrue(summary["submitted"])
                    self.assertEqual(summary["oracle_report_number"], "IE101")
                    self.assertEqual(payload.oracle_report_number, "IE101")
                self.assertEqual(summary["receipts_attached"], 2)
                self.assertFalse(summary["saved"])

    def test_final_step_tracking_confirms_only_the_expected_submitted_report(self):
        self.page.set_content("""
            <h1>Track Submitted Expense Reports</h1>
            <table><tr><th>Report Number</th><th>Purpose</th><th>Report Status</th></tr>
                <tr><td>IE101</td><td>Travel</td><td>Pending Manager Approval</td></tr>
                <tr><td>IE102</td><td>Travel</td><td>Withdrawn</td></tr>
            </table>
            <table><tr><th>Report Number</th><th>Purpose</th><th>Update</th></tr>
                <tr><td>IE102</td><td>Travel</td><td><button onclick="window.edited=true">Update</button></td></tr>
            </table>
        """)
        submitter = self.report_submitter()
        self.assertEqual(submitter._confirmed_submission_number("IE101"), "IE101")
        self.assertEqual(submitter._confirmed_submission_number("IE102"), "")
        self.assertEqual(submitter._confirmed_submission_number(""), "")
        self.assertFalse(self.page.evaluate("!!window.edited"))

    def test_cash_mileage_saved_exactly_and_oracle_rate_is_authoritative(self):
        result = self.engine.enter([CASH, MILEAGE])
        self.assertEqual(result["entered"], [CASH.id, MILEAGE.id])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["oracle_amounts"], {CASH.id: "12.50", MILEAGE.id: "5.00"})
        saved = self.page.evaluate("saved")
        self.assertEqual(saved["cash"][0]["date"], "12-JUL-2026")
        self.assertEqual(saved["cash"][0]["expense_type"], "PARK-session")
        self.assertEqual(saved["cash"][0]["description"], CASH.justification)
        self.assertEqual(saved["cash"][0]["currency"], "USD-session")
        self.assertEqual(saved["cash"][0]["merchant"], "City parking")
        self.assertEqual(saved["mileage"][0]["miles"], "10")
        self.assertEqual(saved["mileage"][0]["unit"], "MI-session")
        self.assertEqual(self.page.evaluate("calculations"), 1)

    def test_retries_do_not_duplicate_or_overwrite_existing_entries(self):
        self.engine.enter([CASH, MILEAGE])
        self.page.evaluate("currencyVisible = false; render()")
        result = self.engine.enter([CASH, MILEAGE])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(len([r for r in self.page.evaluate("saved.cash") if r["date"]]), 1)
        result = self.engine.enter([replace(CASH, amount="99.00")])
        self.assertEqual(result["entered"], [])
        self.assertIn("did not retain amount", result["warnings"][0])
        self.assertEqual(self.page.evaluate("saved.cash[0].amount"), "12.50")

    def test_missing_type_rolls_back_only_new_row_and_continues_mileage(self):
        self.page.evaluate("""() => {
          data.cash[0] = {...blank(), date:'01-JUL-2026', amount:'20',
            description:'User-owned row', expense_type:'PARK', reimbursement:'20.00'};
          render();
          document.querySelector('tr[data-index="0"] input[type=checkbox]').checked = true;
        }""")
        result = self.engine.enter([replace(CASH, expense_type="Unmapped type"), MILEAGE])
        self.assertEqual(result["entered"], [MILEAGE.id])
        self.assertEqual(len(result["warnings"]), 1)
        cash = self.page.evaluate("data.cash")
        self.assertEqual(len(cash), 1)
        self.assertEqual(cash[0]["description"], "User-owned row")
        self.assertEqual(cash[0]["amount"], "20")

    def test_dynamic_add_more_than_initial_rows(self):
        lines = [replace(CASH, id=f"cash-{n}", amount=str(n + 1)) for n in range(13)]
        result = self.engine.enter(lines)
        self.assertEqual(len(result["entered"]), 13)
        self.assertEqual(result["warnings"], [])
        self.assertEqual(self.page.evaluate("adds"), 11)
        self.assertEqual(len([r for r in self.page.evaluate("saved.cash") if r["date"]]), 13)

    def test_non_usd_currency_is_selected_not_assumed(self):
        result = self.engine.enter([replace(CASH, currency="EUR", exchange_rate="1.25")])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(self.page.evaluate("saved.cash[0].currency"), "EUR-session")
        self.assertEqual(self.page.evaluate("saved.cash[0].exchange_rate"), "1.25")
        self.assertEqual(result["oracle_amounts"][CASH.id], "15.63")
        result = self.engine.enter([replace(CASH, id="cash-gbp", currency="GBP", exchange_rate="1.25")])
        self.assertEqual(result["entered"], [])
        self.assertIn("missing or ambiguous", result["warnings"][0])
        self.assertEqual(len([r for r in self.page.evaluate("data.cash") if r["date"]]), 1)

    def test_missing_foreign_exchange_rate_does_not_create_partial_line(self):
        result = self.engine.enter([replace(CASH, currency="EUR"), MILEAGE])
        self.assertEqual(result["entered"], [MILEAGE.id])
        self.assertIn("requires an exchange rate", result["warnings"][0])
        self.assertFalse(any(row["date"] for row in self.page.evaluate("data.cash")))

    def test_incorrect_oracle_reimbursement_is_removed(self):
        self.page.evaluate("""() => {
          const original = save;
          save = () => { original(); data.cash[0].reimbursement = '99.00'; render(); };
        }""")
        result = self.engine.enter([CASH])
        self.assertEqual(result["entered"], [])
        self.assertIn("does not match expected USD", result["warnings"][0])

    def test_review_errors_are_reported_but_saved_information_is_not_an_error(self):
        self.page.set_content(
            '<table><tr><td><h1>Information</h1><div class="x47">Report saved</div></td></tr>'
            '<tr><td><table><tr><td><h1>Error</h1></td></tr></table>'
            '<div class="x47">Employer policy requires attention.</div></td></tr></table>'
        )
        submitter = ReportSubmitter.__new__(ReportSubmitter)
        submitter.browser_page = self.page
        self.assertEqual(submitter._oracle_validation_errors(), ["Employer policy requires attention."])

    def test_portal_punctuation_spacing_matches_without_guessing_another_category(self):
        result = self.engine.enter([
            replace(CASH, expense_type="Transportation (Gas, Parking, Cabs & Other)"),
        ])
        self.assertEqual(result["entered"], [CASH.id])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(self.page.evaluate("saved.cash[0].expense_type"), "TRANS-session")

    def test_failed_save_is_not_reported_as_success(self):
        self.page.evaluate("failSave = true")
        result = self.engine.enter([CASH])
        self.assertEqual(result["entered"], [])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertEqual(len([r for r in self.page.evaluate("data.cash") if r["date"]]), 0)

    def test_cleanup_failure_stops_instead_of_leaving_invalid_data(self):
        self.page.evaluate("failRemove = true")
        with self.assertRaises(ManualCleanupError):
            self.engine.enter([replace(CASH, expense_type="Unknown")])

    def test_scoped_removal_confirmation_is_handled(self):
        self.page.evaluate("confirmRemove = true")
        result = self.engine.enter([replace(CASH, expense_type="Unknown"), MILEAGE])
        self.assertEqual(result["entered"], [MILEAGE.id])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertFalse(any(row["date"] for row in self.page.evaluate("data.cash")))

    def test_failed_mileage_calculation_is_removed_and_cash_continues(self):
        self.page.evaluate("failCalculation = true")
        result = self.engine.enter([MILEAGE, CASH])
        self.assertEqual(result["entered"], [CASH.id])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertFalse(any(row["date"] for row in self.page.evaluate("data.mileage")))

    def test_merchant_must_survive_save_and_details_readback(self):
        self.page.evaluate("dropMerchantOnSave = true")
        result = self.engine.enter([CASH, MILEAGE])
        self.assertEqual(result["entered"], [MILEAGE.id])
        self.assertIn("merchant name", result["warnings"][0])
        self.assertFalse(any(row["date"] for row in self.page.evaluate("data.cash")))

    def test_overlong_merchant_is_removed_without_leaving_details_open(self):
        result = self.engine.enter([replace(CASH, merchant="M" * 81), MILEAGE])
        self.assertEqual(result["entered"], [MILEAGE.id])
        self.assertIn("Merchant Name allows only 80", result["warnings"][0])
        self.assertFalse(any(row["date"] for row in self.page.evaluate("data.cash")))

    def test_unknown_mileage_classification_is_removed(self):
        self.page.goto("about:blank")
        self.page.set_content(FIXTURE.replace("'Mileage - Business'", "'Mileage - Personal'"))
        result = self.engine.enter([MILEAGE])
        self.assertEqual(result["entered"], [])
        self.assertIn("Mileage - Business", result["warnings"][0])
        self.assertFalse(any(row["date"] for row in self.page.evaluate("data.mileage")))

    def test_long_purpose_and_invalid_data_do_not_touch_rows(self):
        result = self.engine.enter([replace(CASH, description="x" * 250), replace(MILEAGE, miles="-1")])
        self.assertEqual(result["entered"], [])
        self.assertEqual(len(result["warnings"]), 2)
        self.assertEqual(self.page.evaluate("data.cash[0].description"), "")
        self.assertEqual(self.page.evaluate("saves"), 0)

    def test_tables_in_frames_are_supported(self):
        self.page.set_content("<iframe></iframe>")
        self.page.frames[1].set_content(FIXTURE)
        # Save must also run in the table's frame, like the submitter's shared helper.
        self.engine.save = lambda: (self.page.frames[1].get_by_role("button", name="Save", exact=True).click() or True)
        result = self.engine.enter([CASH, MILEAGE])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(len(result["entered"]), 2)

    def card_submitter(self):
        submitter = ReportSubmitter(on_status=self.status.append)
        submitter.browser_page = self.page
        submitter._wait_for_oracle_page_stable = Mock()
        # The fixture renders synchronously, including its pagination links.
        previous = submitter.click_expense_table_pagination_previous_in_any_frame
        submitter.click_expense_table_pagination_previous_in_any_frame = lambda **kwargs: previous(
            retry_rounds=1, **kwargs,
        )
        return submitter

    def show_cash_mileage_wizard(self, *, manual_only):
        self.page.evaluate("""
            manualOnly => {
                window.savedForReview = window.submitted = false;
                const manual = document.createElement('section');
                for (const element of [...document.body.children]) {
                    if (element.tagName !== 'SCRIPT') manual.append(element);
                }
                manual.hidden = true;
                document.body.append(manual);
                const screens = ['cards', 'empty', 'allocation', 'review'].map(name => {
                    const section = document.createElement('section');
                    section.id = name;
                    section.hidden = name !== 'cards';
                    document.body.append(section);
                    return section;
                });
                const [cards, empty, allocation, review] = screens;
                const open = target => {
                    for (const section of [...screens, manual]) section.hidden = section !== target;
                };
                cards.innerHTML = `<h2>Credit Card Transactions</h2><div>Step 2 of 6</div>
                    <table><tr><th></th><th>Transaction Date</th><th>Transaction Amount</th>
                      <th>Merchant Name</th><th>Billed Amount (USD)</th></tr>
                    <tr><td><input type="checkbox" ${manualOnly ? 'checked' : ''}></td><td>12-Jul-2026</td><td>25.00 USD</td>
                      <td>Example Shop</td><td>25.00</td></tr></table>`;
                empty.innerHTML = '<div>Step 3 of 6</div><h2>Credit Card Expenses</h2>';
                allocation.innerHTML = '<div>Step 5 of 6</div><h2>Expense Allocations</h2>';
                review.innerHTML = '<div>Step 6 of 6</div><h2>Review</h2>';
                const button = (parent, name, handler) => {
                    const el = document.createElement('button');
                    el.textContent = name;
                    el.addEventListener('click', handler);
                    parent.append(el);
                };
                button(cards, 'Next', () => {
                    if (cards.querySelector('input').checked) {
                        empty.insertAdjacentHTML('beforeend', `<table>
                            <tr><th>Line</th><th>Merchant Name</th><th>Date</th><th>Receipt Amount</th>
                              <th>Expense Type</th><th>Justification</th></tr>
                            <tr><td>1</td><td>Example Shop</td><td>12-Jul-2026</td><td>25.00 USD</td>
                              <td><select><option>Select</option><option>Supplies</option></select></td>
                              <td><input></td></tr></table>`);
                        button(empty, 'Save', () => {});
                    }
                    open(empty);
                });
                button(empty, 'Next', () => open(manual));
                button(manual, 'Next', () => open(allocation));
                button(allocation, 'Next', () => open(review));
                button(review, 'Save', () => { window.savedForReview = true; });
                button(review, 'Submit', () => { window.submitted = true; });
            }
        """, manual_only)

    def test_wizard_saves_verified_cash_and_mileage_in_the_same_report_as_the_cards(self):
        card = SubmissionLine("card", "Example Shop", "2026-07-12", "25.00", "USD", "Supplies",
                              description="Workshop paper")
        cash = [replace(CASH, id=f"cash-{i}", amount=f"{i}.00") for i in range(1, 5)]
        mileage = [replace(MILEAGE, id=f"mileage-{i}", miles=str(2 * i)) for i in range(1, 3)]
        lines = [*cash, *mileage]
        for manual_only in (False, True):
            with self.subTest(manual_only=manual_only):
                self.page.set_content(FIXTURE)
                self.show_cash_mileage_wizard(manual_only=manual_only)
                cards = [] if manual_only else [card]
                payload = SubmissionPayload("Travel", "Manager", lines=cards, manual_lines=lines, manual_only=manual_only)
                result = {}
                self.card_submitter()._execute_wizard_steps(2, "Travel", payload, result)

                self.assertEqual(result["transactions_selected"], len(cards))
                if cards:
                    self.assertEqual(result["card_expense_details"], {
                        "card": {"expense_type": "Supplies", "description": "Workshop paper"},
                    })
                self.assertEqual(result["manual_expenses"]["entered"], [line.id for line in lines])
                self.assertEqual(result["manual_expenses"]["warnings"], [])
                self.assertEqual(result["manual_expenses"]["oracle_amounts"], {
                    "cash-1": "1.00", "cash-2": "2.00", "cash-3": "3.00", "cash-4": "4.00",
                    "mileage-1": "1.00", "mileage-2": "2.00",
                })
                self.assertTrue(self.page.evaluate("window.savedForReview"))
                self.assertFalse(self.page.evaluate("window.submitted"))

    def test_card_details_follow_exact_transactions_not_merchant_or_row_order(self):
        self.page.set_content(CARD_FIXTURE)
        hotel = SubmissionLine(
            "room", "Marriott", "2026-07-12", "45.50", "EUR", "Corporate lodging",
            description="2-night stay at Marriott in Munich",
        )
        dinner = SubmissionLine(
            "dinner", "Marriott", "2026-07-13", "45.50", "EUR", "Employee meals",
            description="Dinner with three entrees at the hotel restaurant in Munich",
        )
        _, applied = self.card_submitter()._apply_expense_types_step3([dinner, hotel])
        self.assertEqual(self.page.locator("select").evaluate_all("(els) => els.map(el => el.value)"),
                         ["Corporate lodging", "Employee meals"])
        self.assertEqual(applied["room"]["description"], hotel.description)
        self.assertEqual(applied["dinner"]["description"], "Employee meals")
        self.assertTrue(any("did not fit" in message for message in self.status))
        self.page.locator("textarea").nth(1).fill("Existing justification")
        _, applied = self.card_submitter()._apply_expense_types_step3([dinner, hotel])
        self.assertEqual(applied["dinner"]["description"], "Existing justification")
        corrected = replace(dinner, description="Team dinner", description_overridden=True)
        _, applied = self.card_submitter()._apply_expense_types_step3([corrected, hotel])
        self.assertEqual(applied["dinner"]["description"], "Team dinner")

    def test_card_details_across_oracle_pages_with_editable_dates_and_missing_receipts(self):
        self.page.set_content("""
          <div id="expenses"></div>
          <script>
          function show(start) {
            let html = start > 1 ? `<a href="#" onclick="show(${start-10});return false">Previous 10</a>` : '';
            if (start < 21) html += `<a href="#" onclick="show(${start+10});return false">Next 10</a>`;
            html += `<table><tr><th></th><th>Line</th><th>Date</th>
              <th>Receipt<br>Amount</th><th>Expense Type</th><th>Merchant Name</th>
              <th>Justification</th><th>Reimbursable Amount (USD)</th><th>Details</th></tr>`;
            for (let n = start; n < start+10 && n <= 25; n++) {
              html += `<tr><td><input type="checkbox"></td><td><a href="#">${n}</a></td>
                <td><input value="${n}-Jul-2026"><a href="#">📅</a></td>
                <td>${n === 1 ? '(12.00)' : '12.00'} USD</td>
                <td><select><option></option><option>Meals</option></select></td>
                <td>Example Cafe</td><td><input type="hidden"><input></td><td>10.00</td><td>Details</td></tr>`;
            }
            document.getElementById('expenses').innerHTML = html +
              '<tr><th colspan="7">Total</th><td>100</td><td></td></tr></table>';
          }
          show(1);
          </script>
        """)
        lines = [
            SubmissionLine(str(n), "Example Cafe", f"2026-07-{n:02}", "-12" if n == 1 else "12", "USD",
                           "Meals", receipt_missing=n <= 5, description="" if n <= 5 else f"Lunch {n}")
            for n in range(25, 0, -1)
        ]
        assignments, applied = self.card_submitter()._apply_expense_types_step3(lines)
        self.assertEqual(len(assignments), 25)
        for n in range(1, 26):
            self.assertEqual(assignments[n].line_id, str(n))
            self.assertEqual(applied[str(n)], {
                "expense_type": "Meals", "description": "Meals" if n <= 5 else f"Lunch {n}",
            })
        self.assertEqual(self.page.locator('td input:not([type])').last.input_value(), "Lunch 25")

    def test_card_details_recheck_live_date_before_writing(self):
        self.page.set_content(
            CARD_FIXTURE.replace("Original Amount", 'Original Amount<span hidden>Sort</span>')
            .replace("<th>Receipt Date</th>", '<th colheadertxt="Receipt Date">Date 📅</th>')
            .replace("12-Jul-2026", '<input value="12-Jul-2026">')
        )
        submitter = self.card_submitter()
        frame, rows = submitter._step3_visible_lines()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["date"], "12-Jul-2026")
        self.page.locator("input").fill("14-Jul-2026")
        line = SubmissionLine("room", "Marriott", "2026-07-12", "45.50", "EUR", "Corporate lodging")
        with self.assertRaisesRegex(RuntimeError, "Could not verify"):
            submitter._apply_step3_card_details(frame, rows[0], line)
        self.assertEqual(self.page.locator("select").first.input_value(), "Select")

    def test_receipt_missing_step_does_not_advance_after_an_unverified_checkbox(self):
        self.page.set_content("""
            <div>Step 3 of 6</div>
            <div id="view"></div>
            <template id="expenses">
                <h2>Business Expenses</h2>
                <table><tr><th>Line</th><th>Merchant Name</th><th>Date</th><th>Receipt Amount</th>
                    <th>Expense Type</th><th>Details</th></tr>
                <tr><td>1</td><td>Example Cafe</td><td>12-Jul-2026</td><td>10.00 USD</td><td>Meals</td>
                    <td><button onclick="openDetails(1)">Details</button></td></tr>
                <tr><td>2</td><td>Example Cafe</td><td>13-Jul-2026</td><td>12.00 USD</td><td>Meals</td>
                    <td><button onclick="openDetails(2)">Details</button></td></tr>
                </table>
            </template>
            <template id="detail">
                <label><input type="checkbox" id="missing" onchange="if (line === 2) this.checked = false">
                    Original Receipt Missing
                </label>
                <button onclick="actions.push('returned ' + line); show(expenses)">Return</button>
            </template>
            <script>
                let line;
                window.actions = [];
                function show(template) { view.replaceChildren(template.content.cloneNode(true)); }
                function openDetails(n) { line = n; actions.push('opened ' + n); show(detail); }
                show(expenses);
            </script>
        """)
        lines = [
            SubmissionLine("one", "Example Cafe", "2026-07-12", "10.00", "USD", "Meals", receipt_missing=True),
            SubmissionLine("two", "Example Cafe", "2026-07-13", "12.00", "USD", "Meals", receipt_missing=True),
        ]
        submitter = self.card_submitter()
        submitter._wait_for_step3_business_expenses = Mock()
        submitter._apply_expense_types_step3 = Mock(return_value=({2: lines[1], 1: lines[0]}, {}))
        submitter._step3_advance_with_error_recovery = Mock()
        result = {}

        with self.assertRaisesRegex(RuntimeError, "Original Receipt Missing for line 2"):
            submitter._execute_wizard_steps(3, "Draft", SubmissionPayload("Draft", "Manager", lines), result)

        self.assertEqual(self.page.evaluate("window.actions"), ["opened 1", "returned 1", "opened 2"])
        self.assertFalse(self.page.locator("#missing").is_checked())
        self.assertNotIn("receipt_missing_marked", result)
        submitter._step3_advance_with_error_recovery.assert_not_called()

    def test_step3_stops_on_oracles_java_error_and_only_accepts_step4_as_success(self):
        for scenario, expected_actions in (
            ("before", []), ("save", ["save"]), ("next", ["save", "next"]),
            ("other page", ["save", "next"]), ("success", ["save", "next"]),
        ):
            with self.subTest(scenario=scenario):
                self.page.set_content(f"""
                    <div id="step">Step 3 of 6</div>
                    <div id="error" {'hidden' if scenario != 'before' else ''}>
                        <h2>Error</h2><div>java.lang.ArrayIndexOutOfBoundsException</div>
                    </div>
                    <button onclick="act('save')">Save</button>
                    <button onclick="act('next')">Next</button>
                    <script>
                        window.actions = [];
                        function act(action) {{
                            actions.push(action);
                            if (action === '{scenario}') error.hidden = false;
                            else if (action === 'next') {{
                                step.textContent = '{'Rows 1 - 4 of 6' if scenario == 'other page' else 'Step 4 of 6'}';
                            }}
                        }}
                    </script>
                """)
                submitter = self.card_submitter()
                if scenario == "success":
                    submitter._step3_advance_with_error_recovery({}, {})
                else:
                    error = "Could not advance" if scenario == "other page" else "ArrayIndexOutOfBoundsException"
                    with self.assertRaisesRegex(RuntimeError, error):
                        submitter._step3_advance_with_error_recovery({}, {})
                self.assertEqual(self.page.evaluate("window.actions"), expected_actions)

    def test_card_scan_distinguishes_unreadable_duplicate_and_repeated_pages(self):
        for html, message in (
            (CARD_FIXTURE.replace("Original Amount", "Reimbursable Amount"), "any .* rows on page 1"),
            (CARD_FIXTURE.replace("<td>2</td>", "<td>1</td>"), "Duplicate .* on page 1"),
            (CARD_FIXTURE + '<a href="#">Next 10</a>', "page 2 repeated"),
        ):
            with self.subTest(message=message):
                self.page.set_content(html)
                with self.assertRaisesRegex(RuntimeError, message):
                    self.card_submitter()._step3_scan_line_numbers()
                self.assertEqual(self.page.locator("select").first.input_value(), "Select")

    def test_identical_charges_can_share_one_receipt_only_with_identical_edits(self):
        line = SubmissionLine("room", "Marriott", "2026-07-12", "45.50", "EUR", "Corporate lodging",
                              receipt_path="statement.pdf")
        self.page.set_content(CARD_FIXTURE.replace("13-Jul-2026", "12-Jul-2026"))
        other = replace(line, line_id="second")
        with self.assertRaisesRegex(RuntimeError, "Could not uniquely identify"):
            self.card_submitter()._apply_expense_types_step3([line, replace(other, description="Other")])
        self.assertEqual(self.page.locator("select").first.input_value(), "Select")
        assigned, applied = self.card_submitter()._apply_expense_types_step3([line, other])
        self.assertEqual(assigned, {1: line, 2: other})
        self.assertEqual(set(applied), {"room", "second"})

    def test_card_details_refuse_ambiguous_rows_and_nonexact_options(self):
        line = SubmissionLine("room", "Marriott", "2026-07-12", "45.50", "EUR", "Corporate lodging")
        self.page.set_content(CARD_FIXTURE.replace("13-Jul-2026", "12-Jul-2026"))
        with self.assertRaisesRegex(RuntimeError, "Could not uniquely identify"):
            self.card_submitter()._apply_expense_types_step3([line])
        self.assertEqual(self.page.locator("select").first.input_value(), "Select")
        self.page.set_content(CARD_FIXTURE)
        with self.assertRaisesRegex(RuntimeError, "exact expense type"):
            self.card_submitter()._apply_expense_types_step3([replace(line, expense_type="Lodging")])
        self.assertEqual(self.page.locator("select").first.input_value(), "Select")


class SubmissionServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.service = ExpenseService(self.root)
        self.group = self.service.create_expense_report_group("Travel")
        self.service._settings_path().write_text(json.dumps({
            "legacy_url": "https://oracle.example.test", "approver": "Manager",
            "portal_expense_types": ["Hotel"],
        }))
        save_expense_lines_cache(self.root, [{
            "line_id": "p0:r1", "merchant_name": "Hotel", "amount": "25.00",
            "transaction_date": "2026-07-12", "currency": "USD", "page_index": 2, "row_index": 4,
        }])
        self.service.assign_transactions_to_report(["p0:r1"], self.group.id)
        self.service.mark_receipt_missing("p0:r1")
        matches = load_receipt_line_matches(self.root)
        matches["p0:r1"]["suggested_expense_type"] = "Hotel"
        save_receipt_line_matches(self.root, matches)
        self.store = ManualExpenseStore(self.root)
        self.cash = self.store.save(
            kind="cash", transaction_date=CASH.date, description=CASH.description,
            merchant=CASH.merchant, expense_type=CASH.expense_type, amount=CASH.amount,
            report_id=self.group.id,
        )
        self.mileage = self.store.save(
            kind="mileage", transaction_date=MILEAGE.date, description=MILEAGE.description,
            miles=MILEAGE.miles, report_id=self.group.id,
        )
        self.unavailable_cash = self.store.save(
            kind="cash", transaction_date=CASH.date, description="Unavailable report",
            merchant="Other", expense_type="Parking", amount="1", report_id="other",
        )
        self.submitter = Mock()
        self.submitter._cdp_http_url = "http://127.0.0.1:12345"
        self.submitter.scraped_expense_type_options = []
        self.submitter.submit.side_effect = lambda *a, **k: {"submitted": False}
        self.factory = patch("browser.submitter.ReportSubmitter", return_value=self.submitter)
        self.factory.start()
        self.addCleanup(self.factory.stop)

    def test_regular_report_includes_its_cash_and_mileage_with_the_card_charges(self):
        self.service.run_submission(self.group.id)

        payload = self.submitter.submit.call_args.args[1]
        self.assertFalse(payload.manual_only)
        self.assertEqual([r.line_id for r in payload.lines], ["p0:r1"])
        self.assertEqual(
            [(row.id, row.kind, row.date, row.description, row.merchant, row.expense_type, row.amount, row.miles)
             for row in payload.manual_lines],
            [
                (self.cash.id, "cash", CASH.date, CASH.description, CASH.merchant, CASH.expense_type, CASH.amount, ""),
                (self.mileage.id, "mileage", MILEAGE.date, MILEAGE.description, "", "", self.mileage.amount, MILEAGE.miles),
            ],
        )

    def test_explicit_card_only_does_not_read_drafts(self):
        with patch.object(ManualExpenseStore, "list", side_effect=AssertionError("Must not read drafts")):
            self.service.run_submission(self.group.id, include_cash=False, include_mileage=False)
        payload = self.submitter.submit.call_args.args[1]
        self.assertEqual(payload.manual_lines, [])
        self.assertEqual([r.line_id for r in payload.lines], ["p0:r1"])
        self.assertEqual(ReportSubmitter._step2_line_locator(payload.lines[0]), (2, 4))

    def test_unavailable_report_drafts_can_be_prepared_without_any_card_lines(self):
        self.service.delete_expense_report_group(self.group.id)
        save_expense_lines_cache(self.root, [])
        self.service.history.create({
            "submitted_at": "2026-07-14",
            "expenses": [{"kind": "cash", "id": self.cash.id}],
            "receipts": [],
        })
        self.assertEqual(
            {draft.id for draft in self.service.list_submission_manual_drafts("__uncategorized__")},
            {self.mileage.id, self.unavailable_cash.id},
        )
        self.service.run_submission("__uncategorized__")
        payload = self.submitter.submit.call_args.args[1]
        self.assertTrue(payload.manual_only)
        self.assertEqual(payload.lines, [])
        self.assertCountEqual([draft.id for draft in payload.manual_lines], [self.mileage.id, self.unavailable_cash.id])
        self.assertIn(self.mileage, self.store.list())
        with self.assertRaisesRegex(RuntimeError, "Choose at least one"):
            self.service.run_submission("__uncategorized__", include_cash=False, include_mileage=False)

    def test_confirmed_manual_only_report_archives_only_manual_entries_on_request(self):
        def finish(_url, payload, **_kwargs):
            payload.oracle_report_number = "IE104"
            return {
                "submitted": True, "oracle_report_number": "IE104",
                "manual_expenses": {"entered": [self.cash.id], "warnings": [], "oracle_amounts": {}},
            }

        self.submitter.submit.side_effect = finish
        self.service.run_submission(self.group.id, include_cash=True, include_mileage=False, manual_only=True)
        self.assertEqual(self.service.confirmed_oracle_report_number(self.group.id), "IE104")
        self.assertEqual(self.service.history.list(), [])

        saved = self.service.mark_report_submitted(self.group.id)

        self.assertEqual(saved["line_count"], 0)
        self.assertEqual([row["id"] for row in self.service.history.get(saved["history_id"])["expenses"]], [self.cash.id])
        self.assertEqual(self.service.get_report_readiness("__uncategorized__").total_lines, 1)
        active = {row.line_id for row in self.service.get_transactions(include_manual=True)}
        self.assertIn(self.mileage.matching_id, active)
        self.assertNotIn(self.cash.matching_id, active)
        self.assertIn(self.cash, self.store.list())

    def test_missing_receipt_approval_survives_preparation_without_an_attachment(self):
        self.assertEqual(self.service.approve_matches(["p0:r1"]), 1)
        self.assertEqual(self.service.prepare_report_for_submission(self.group.id)["receipt_missing_marked"], 1)
        self.assertTrue(self.service.get_transactions()[0].approved)

        self.service.run_submission(self.group.id)

        [line] = self.submitter.submit.call_args.args[1].lines
        self.assertTrue(line.receipt_missing)
        self.assertIsNone(line.receipt_path)

    def test_all_and_uncategorized_submit_only_ready_lines_without_reassigning(self):
        lines, _ = load_expense_lines_cache(self.root)
        save_expense_lines_cache(self.root, [
            *lines,
            {"line_id": "unassigned", "merchant_name": "Inn", "expense_type_override": "Hotel"},
            {"line_id": "not-ready", "merchant_name": "Parking", "expense_type_override": "Hotel"},
        ])
        receipt = self.root / "inn.png"
        receipt.touch()
        save_receipt_line_matches(self.root, {
            **load_receipt_line_matches(self.root),
            "unassigned": {"best_receipt": str(receipt), "confidence": 0.99},
        })
        save_approved_matches(self.root, {"not-ready": {"source_file": str(receipt), "approved": True}})
        unassigned_cash = self.store.save(
            kind="cash", transaction_date=CASH.date, description="Airport parking",
            merchant=CASH.merchant, expense_type=CASH.expense_type, amount=CASH.amount,
        )

        for scope, total, card_ids, cash_ids in (
            ("__uncategorized__", 2, ["unassigned"], [unassigned_cash.id, self.unavailable_cash.id]),
            ("", 3, ["p0:r1", "unassigned"], [self.cash.id, unassigned_cash.id, self.unavailable_cash.id]),
        ):
            with self.subTest(scope=scope):
                readiness = self.service.get_report_readiness(scope)
                self.assertEqual((readiness.total_lines, readiness.submittable_lines), (total, len(card_ids)))
                self.assertEqual(readiness.needs_fix_line_ids, ["not-ready"])
                prepared = self.service.prepare_report_for_submission(scope)
                self.assertEqual((prepared["ready_total"], prepared["skipped_missing_receipt"]), (len(card_ids), 1))
                self.service.run_submission(scope, include_cash=False, include_mileage=False)
                self.assertEqual(self.submitter.submit.call_args.args[1].manual_lines, [])
                self.service.run_submission(scope, include_cash=True, include_mileage=False)
                payload = self.submitter.submit.call_args.args[1]
                self.assertEqual([line.line_id for line in payload.lines], card_ids)
                self.assertCountEqual([row.id for row in payload.manual_lines], cash_ids)
                self.assertEqual(payload.lines[-1].receipt_path, str(receipt))

        self.assertEqual(self.service.get_expense_report_groups(), [replace(self.group, line_ids=["p0:r1"])])

    def test_resuming_after_card_review_keeps_excluded_charges_out_of_the_draft(self):
        lines, _ = load_expense_lines_cache(self.root)
        save_expense_lines_cache(self.root, [
            *lines, {"line_id": "other", "merchant_name": "Inn", "expense_type_override": "Hotel"},
        ])
        self.service.mark_receipt_missing("other")
        confirm = Mock(return_value=True)
        self.service.run_submission(self.group.id, confirm_partial=confirm)
        self.assertIsNone(self.submitter.submit.call_args.args[1].confirm_partial)

        def interrupted(url, payload, **kwargs):
            self.assertIs(payload.confirm_partial, confirm)
            payload.lines = [line for line in payload.lines if line.line_id != "other"]
            raise RuntimeError("Disconnected after Step 2")

        self.submitter.submit.side_effect = interrupted
        with self.assertRaisesRegex(RuntimeError, "Disconnected"):
            self.service.run_submission("", confirm_partial=confirm)
        self.submitter.submit.side_effect = None
        self.submitter.submit.return_value = {"submitted": False}
        result = self.service.run_submission("")
        self.assertEqual(result["excluded_card_line_ids"], ["other"])
        self.assertEqual([line.line_id for line in self.submitter.submit.call_args.args[1].lines], ["p0:r1"])
        self.assertEqual(self.service.get_report_readiness("").total_lines, 2)

    def test_resuming_all_reuses_the_oracle_draft_only_for_the_same_lines(self):
        self.submitter.submit.side_effect = RuntimeError("Oracle paused")
        with patch("web.service.date") as clock, self.assertRaisesRegex(RuntimeError, "Oracle paused"):
            clock.today.return_value = date(2026, 12, 16)
            self.service.run_submission("", oracle_report_name="  Customer visits  ")
        draft_name = self.submitter.submit.call_args.args[1].report_name
        self.assertEqual(draft_name, "Customer visits - 2026-12-16")
        self.assertIsNone(self.service.get_pending_submission("__uncategorized__"))

        lines, _ = load_expense_lines_cache(self.root)
        changed_lines = [
            *lines, {"line_id": "new", "merchant_name": "Inn", "expense_type_override": "Hotel"},
        ]
        save_expense_lines_cache(self.root, changed_lines)
        self.service.mark_receipt_missing("new")
        self.submitter.submit.reset_mock(side_effect=True)
        with self.assertRaisesRegex(RuntimeError, "Discard & Start Fresh"):
            self.service.run_submission("")
        self.submitter.submit.assert_not_called()

        save_expense_lines_cache(self.root, lines)
        self.submitter.submit.return_value = {"submitted": False}
        with patch("web.service.date") as clock:
            clock.today.return_value = date(2026, 12, 17)
            self.service.run_submission("")
        self.assertEqual(self.submitter.submit.call_args.args[1].report_name, draft_name)
        self.assertEqual(self.submitter.submit.call_args.kwargs["resume_cdp_url"], self.submitter._cdp_http_url)

        save_expense_lines_cache(self.root, changed_lines)
        self.service.run_submission("")
        update = self.submitter.submit.call_args.args[1]
        self.assertEqual(update.report_name, draft_name)
        self.assertTrue(update.require_existing_report)
        self.assertCountEqual([line.line_id for line in update.lines], ["new", "p0:r1"])
        self.assertIsNone(self.submitter.submit.call_args.kwargs["resume_cdp_url"])

        save_expense_lines_cache(self.root, changed_lines[1:])
        self.service.run_submission("")
        new_draft = self.submitter.submit.call_args.args[1]
        self.assertNotEqual(new_draft.report_name, draft_name)
        self.assertFalse(new_draft.require_existing_report)
        self.assertFalse(new_draft.find_existing_report)

    def test_named_report_supplies_the_purpose_and_keeps_its_date_on_reopen(self):
        self.submitter.submit.side_effect = None
        self.submitter.submit.return_value = {"saved": True, "submitted": False}
        with patch("web.service.date") as clock:
            clock.today.return_value = date(2026, 12, 16)
            self.service.run_submission(self.group.id)
            first = self.submitter.submit.call_args.args[1]
            clock.today.return_value = date(2026, 12, 17)
            self.service.run_submission(self.group.id)
        self.assertEqual(first.report_name, "Travel - 2026-12-16")
        self.assertFalse(first.find_existing_report)
        reopened = self.submitter.submit.call_args.args[1]
        self.assertEqual(reopened.report_name, first.report_name)
        self.assertTrue(reopened.require_existing_report)

    def test_new_drafts_bound_custom_and_local_names_without_changing_the_local_report(self):
        local_name = "Regional planning conference and other sessions"
        self.service.rename_expense_report_group(self.group.id, local_name)
        with patch("web.service.date") as clock:
            clock.today.return_value = date(2026, 12, 16)
            self.service.run_submission("", oracle_report_name=" Customer  visits across multiple cities ")
            ungrouped = self.submitter.submit.call_args.args[1]
            self.service.run_submission(self.group.id)
            named = self.submitter.submit.call_args.args[1]

        self.assertEqual(ungrouped.report_name, "Customer visits - 2026-12-16")
        self.assertEqual(named.report_name, "Regional planning - 2026-12-16")
        self.assertEqual(named.new_report_name, named.report_name)
        self.assertEqual(self.service._load_submission_state()["report_name"], named.report_name)
        self.assertEqual(self.service.get_expense_report_groups()[0].name, local_name)

    def test_reopening_a_prepared_selection_uses_the_saved_purpose_and_cards(self):
        lines, _ = load_expense_lines_cache(self.root)
        save_expense_lines_cache(self.root, [
            *lines, {"line_id": "unavailable", "merchant_name": "Inn", "expense_type_override": "Hotel"},
        ])
        self.service.mark_receipt_missing("unavailable")

        def prepare(_url, payload, **_kwargs):
            payload.lines = [line for line in payload.lines if line.line_id != "unavailable"]
            return {"submitted": False}

        self.submitter.submit.side_effect = prepare
        self.service.run_submission("")
        draft_name = self.submitter.submit.call_args.args[1].report_name
        restarted = ExpenseService(self.root)

        self.submitter.submit.side_effect = RuntimeError("Could not reopen draft")
        with self.assertRaisesRegex(RuntimeError, "Could not reopen draft"):
            restarted.run_submission("")
        payload = self.submitter.submit.call_args.args[1]
        self.assertEqual(payload.report_name, draft_name)
        self.assertTrue(payload.require_existing_report)
        self.assertEqual([line.line_id for line in payload.lines], ["p0:r1", "unavailable"])
        self.assertIsNone(self.submitter.submit.call_args.kwargs["resume_cdp_url"])
        self.assertIsNone(restarted.get_pending_submission(""))

        self.submitter.submit.side_effect = None
        self.submitter.submit.return_value = {"submitted": False}
        result = restarted.run_submission("")
        self.assertEqual(self.submitter.submit.call_args.args[1].report_name, draft_name)
        self.assertNotIn("excluded_card_line_ids", result)

    def test_start_new_draft_bypasses_the_completed_draft_but_not_an_incomplete_run(self):
        self.service.run_submission("", oracle_report_number="IE101")
        with self.assertRaisesRegex(RuntimeError, "either"):
            self.service.run_submission("", oracle_report_number="IE101", start_new_draft=True)

        self.service.run_submission("", oracle_report_name="Training", start_new_draft=True)
        payload = self.submitter.submit.call_args.args[1]
        self.assertFalse(payload.find_existing_report)
        self.assertFalse(payload.require_existing_report)
        self.assertFalse(payload.oracle_report_number)
        self.assertTrue(payload.report_name.startswith("Training - "))

        state = self.service._load_submission_state()
        self.service._save_submission_state({**state, "completed": False})
        with self.assertRaisesRegex(RuntimeError, "Discard & Start Fresh"):
            self.service.run_submission("", start_new_draft=True)

    def test_unverified_lookup_does_not_save_the_browser_that_opened_an_unrelated_draft(self):
        self.submitter.submit.side_effect = RuntimeError("Interrupted")
        with self.assertRaisesRegex(RuntimeError, "Interrupted"):
            self.service.run_submission("")
        pending = self.service.get_pending_submission("")

        self.submitter._cdp_http_url = "http://127.0.0.1:23456"
        self.submitter.submit.side_effect = OracleDraftNotVerified("No verified match")
        with self.assertRaisesRegex(OracleDraftNotVerified, "No verified match"):
            self.service.run_submission("")

        self.assertEqual(self.service.get_pending_submission(""), pending)

    def test_explicit_report_number_overrides_latest_draft_and_is_reused(self):
        self.service.run_submission("")
        self.submitter.submit.side_effect = None
        self.submitter.submit.return_value = {"submitted": False, "oracle_report_number": "IE101"}
        self.service.run_submission("", oracle_report_number=" ie101 ")
        payload = self.submitter.submit.call_args.args[1]
        self.assertEqual(payload.oracle_report_number, "IE101")
        self.assertTrue(payload.require_existing_report)
        self.assertIsNone(self.submitter.submit.call_args.kwargs["resume_cdp_url"])

        self.service.run_submission("")
        self.assertEqual(self.submitter.submit.call_args.args[1].oracle_report_number, "IE101")

    def test_resume_can_supply_a_missing_report_number_without_using_the_old_browser(self):
        self.submitter.submit.side_effect = RuntimeError("Oracle paused")
        with self.assertRaisesRegex(RuntimeError, "Oracle paused"):
            self.service.run_submission("")
        pending = self.service.get_pending_submission("")
        self.submitter.submit.side_effect = None
        self.submitter.submit.return_value = {"saved": True, "submitted": False}

        self.service.run_submission("", oracle_report_number="ie101")

        payload = self.submitter.submit.call_args.args[1]
        self.assertEqual(payload.report_name, pending["report_name"])
        self.assertEqual(payload.oracle_report_number, "IE101")
        self.assertTrue(payload.require_existing_report)
        self.assertIsNone(self.submitter.submit.call_args.kwargs["resume_cdp_url"])
        self.assertEqual(self.service._load_submission_state()["oracle_report_number"], "IE101")

    def test_submission_uses_approved_receipt_description_even_if_previously_disabled(self):
        receipt = self.root / "sample.jpg"
        receipt.write_bytes(b"synthetic receipt")
        save_receipt_line_matches(self.root, {"p0:r1": {
            "best_receipt": str(receipt), "confidence": 0.99,
            "suggested_expense_type": "Hotel", "rich_description": "Hotel stay in Munich",
        }})
        save_approved_matches(self.root, {"p0:r1": {"source_file": str(receipt), "approved": True}})
        settings = json.loads(self.service._settings_path().read_text())
        settings["generate_rich_descriptions"] = False
        self.service._settings_path().write_text(json.dumps(settings))
        self.service.run_submission(self.group.id)
        line = self.submitter.submit.call_args.args[1].lines[0]
        self.assertEqual(line.expense_type, "Hotel")
        self.assertEqual(line.description, "Hotel stay in Munich")

    def test_manual_details_survive_receipt_changes_and_flow_to_submission(self):
        settings = json.loads(self.service._settings_path().read_text())
        settings["portal_expense_types"].append("Parking")
        self.service._settings_path().write_text(json.dumps(settings))
        self.service.unmark_receipt_missing("p0:r1")
        self.service.update_transaction_details("p0:r1", expense_type="Parking", description="Airport garage")
        self.service.mark_receipt_missing("p0:r1")

        self.assertTrue(self.service.get_report_readiness(self.group.id).ready)
        self.assertEqual(self.service.prepare_report_for_submission(self.group.id)["classified"], 1)
        self.service.run_submission(self.group.id)
        line = self.submitter.submit.call_args.args[1].lines[0]
        self.assertTrue(line.receipt_missing)
        self.assertEqual(line.expense_type, "Parking")
        self.assertEqual(line.description, "Airport garage")
        self.assertTrue(line.description_overridden)

    def test_manual_expense_types_can_be_excluded_independently(self):
        for cash, mileage, expected in (
            (True, False, [self.cash.id]), (False, True, [self.mileage.id]),
            (True, True, [self.cash.id, self.mileage.id]),
        ):
            with self.subTest(cash=cash, mileage=mileage):
                self.service.run_submission(self.group.id, include_cash=cash, include_mileage=mileage)
                payload = self.submitter.submit.call_args.args[1]
                self.assertEqual([r.id for r in payload.manual_lines], expected)
                self.assertEqual([r.line_id for r in payload.lines], ["p0:r1"])
        self.assertEqual(len(self.store.list()), 3)
        state = self.service._load_submission_state()
        self.assertTrue(state["completed"])
        self.assertIn("manual_expenses", state["result"])

    def test_foreign_exchange_rate_is_carried_to_oracle_payload(self):
        foreign = self.store.save(
            kind="cash", transaction_date=CASH.date, description="Foreign parking",
            merchant=CASH.merchant, expense_type=CASH.expense_type, amount="10",
            currency="EUR", exchange_rate="1.25", report_id=self.group.id,
        )
        self.service.run_submission(self.group.id, include_cash=True)
        payload = self.submitter.submit.call_args.args[1]
        self.assertEqual(next(row for row in payload.manual_lines if row.id == foreign.id).exchange_rate, "1.25")

    def test_unreadable_manual_drafts_stop_the_default_submission(self):
        self.store.path.write_text("invalid json")
        with self.assertRaisesRegex(RuntimeError, "Could not load cash and mileage drafts"):
            self.service.run_submission(self.group.id)
        self.submitter.submit.assert_not_called()

    def test_resume_preserves_the_original_manual_expense_selection(self):
        self.submitter.submit.side_effect = RuntimeError("Interrupted")
        with self.assertRaisesRegex(RuntimeError, "Interrupted"):
            self.service.run_submission(self.group.id, include_cash=False, include_mileage=True)
        self.submitter.submit.reset_mock(side_effect=True)
        with self.assertRaisesRegex(RuntimeError, "changing the cash/mileage selection"):
            self.service.run_submission(self.group.id)
        self.submitter.submit.assert_not_called()


class WizardIsolationTests(unittest.TestCase):
    def submitter(self):
        submitter = ReportSubmitter()
        submitter.browser_page = Mock()
        submitter.set_status = Mock()
        submitter._wait_for_oracle_page_stable = Mock()
        submitter.wait_for_wizard_next_enabled_and_click = Mock(return_value=True)
        submitter._detect_wizard_step = Mock(return_value=4)
        submitter._wait_for_step6_attachments = Mock()
        submitter._attach_receipts_step6 = Mock(return_value=1)
        submitter._oracle_validation_errors = Mock(return_value=[])
        submitter.click_save_button_wizard_in_any_frame = Mock(return_value=True)
        return submitter

    def test_html_receipt_is_staged_as_a_pdf_for_oracle(self):
        with tempfile.TemporaryDirectory() as temp, patch("browser.submitter.APP_DIR", Path(temp)):
            html = b"<h1>Sample Air</h1><p>Payment amount: USD 42.00</p>"
            path = Path(temp) / "seat.HTM"
            path.write_bytes(html)
            staged = self.submitter()._stage_attachment_file("s6_0", path)
            self.assertEqual(staged.name, "s6_0_seat.pdf")
            self.assertEqual(path.read_bytes(), html)
            with pymupdf.open(staged) as document:
                self.assertIn("Payment amount: USD 42.00", document[0].get_text())

    def test_retry_uses_current_oracle_step_without_reopening_report(self):
        submitter = self.submitter()
        submitter._on_recovery = Mock(return_value=True)
        submitter._reconnect_to_cdp = Mock(return_value=True)
        submitter._detach_playwright = Mock()
        submitter.open_browser = Mock()
        submitter._detect_wizard_step.side_effect = [2, 3]
        submitter._execute_wizard_steps = Mock(side_effect=[RuntimeError("Oracle blocked Next"), None])

        submitter.submit(
            "https://oracle.example.test", SubmissionPayload("Travel", "Manager"),
            resume_cdp_url="http://127.0.0.1:12345",
        )

        self.assertEqual([call.args[0] for call in submitter._execute_wizard_steps.call_args_list], [2, 3])
        submitter._on_recovery.assert_called_once()
        submitter.open_browser.assert_not_called()

    def test_no_optional_lines_bypasses_entry_entirely(self):
        submitter = self.submitter()
        with patch("browser.submitter.OracleManualEntry") as entry:
            submitter._execute_wizard_steps(4, "Travel", SubmissionPayload("Travel", "Manager"), {})
        entry.assert_not_called()
        self.assertEqual(submitter.wait_for_wizard_next_enabled_and_click.call_count, 2)
        submitter._attach_receipts_step6.assert_called_once_with([])

    def test_manual_only_draft_verifies_empty_card_selection_and_enters_both_types(self):
        submitter = self.submitter()
        submitter.wait_for_step2_credit_card_transactions = Mock()
        submitter._wizard_any_frame_on_step = Mock(return_value=False)
        submitter._scrape_wizard_step = Mock(side_effect=[2, 2, 3, 4])
        submitter._select_step2 = Mock()
        submitter._step3_visible_lines = Mock(return_value=(None, []))
        submitter._step3_table_can_advance = Mock(return_value=False)
        submitter._step3_full_body_text = Mock(return_value="")
        submitter._apply_expense_types_step3 = Mock()
        submitter._detect_wizard_step = Mock(return_value=6)
        payload = SubmissionPayload("Travel", "Manager", manual_lines=[CASH, MILEAGE], manual_only=True)
        result = {}
        with patch("browser.submitter.OracleManualEntry") as entry:
            entry.return_value.enter.return_value = {"entered": [CASH.id, MILEAGE.id], "warnings": []}
            submitter._execute_wizard_steps(2, "Travel", payload, result)
            entry.return_value.enter.assert_called_once_with([CASH, MILEAGE])

        submitter._select_step2.assert_called_once_with(payload, result)
        submitter._apply_expense_types_step3.assert_not_called()
        self.assertEqual(result["manual_expenses"]["entered"], [CASH.id, MILEAGE.id])

    def test_wizard_does_not_advance_if_any_selected_manual_entry_is_missing(self):
        submitter = self.submitter()
        entry = Mock()
        entry.enter.return_value = {
            "entered": [CASH.id], "warnings": ["Oracle could not calculate this trip."],
            "oracle_amounts": {CASH.id: "12.50"},
        }
        payload = SubmissionPayload("Travel", "Manager", manual_lines=[CASH, MILEAGE])
        with patch("browser.submitter.OracleManualEntry", return_value=entry):
            with self.assertRaisesRegex(RuntimeError, "Oracle could not calculate this trip"):
                submitter._execute_wizard_steps(4, "Travel", payload, {})
        entry.remove.assert_not_called()
        submitter.wait_for_wizard_next_enabled_and_click.assert_not_called()
        submitter._attach_receipts_step6.assert_not_called()
        submitter.click_save_button_wizard_in_any_frame.assert_not_called()

    def test_oracle_blocking_next_keeps_verified_manual_entries_in_the_report(self):
        submitter = self.submitter()
        submitter._oracle_validation_errors.return_value = ["Please review the exchange rate."]
        entry = Mock()
        entry.enter.return_value = {"entered": [CASH.id], "warnings": [], "oracle_amounts": {CASH.id: "12.50"}}
        summary = {}
        with patch("browser.submitter.OracleManualEntry", return_value=entry):
            with self.assertRaisesRegex(RuntimeError, "Please review the exchange rate"):
                submitter._execute_wizard_steps(
                    4, "Travel", SubmissionPayload("Travel", "Manager", manual_lines=[CASH]), summary,
                )
        entry.remove.assert_not_called()
        self.assertEqual(summary["manual_expenses"]["entered"], [CASH.id])
        submitter.wait_for_wizard_next_enabled_and_click.assert_called_once()
        submitter._attach_receipts_step6.assert_not_called()

    def test_accepted_step4_keeps_optional_lines(self):
        submitter = self.submitter()
        submitter._detect_wizard_step.return_value = 5
        entry = Mock()
        entry.created = [CASH]
        entry.enter.return_value = {"entered": [CASH.id], "warnings": [], "oracle_amounts": {CASH.id: "12.50"}}
        summary = {}
        with patch("browser.submitter.OracleManualEntry", return_value=entry):
            submitter._execute_wizard_steps(
                4, "Travel", SubmissionPayload("Travel", "Manager", manual_lines=[CASH]), summary,
            )
        entry.remove.assert_not_called()
        self.assertEqual(summary["manual_expenses"]["entered"], [CASH.id])
        submitter._attach_receipts_step6.assert_called_once()

    def test_oracle_can_skip_empty_allocations_without_duplicate_navigation(self):
        submitter = self.submitter()
        submitter._detect_wizard_step.return_value = 6
        entry = Mock()
        entry.created = [MILEAGE]
        entry.enter.return_value = {"entered": [MILEAGE.id], "warnings": [], "oracle_amounts": {MILEAGE.id: "7.60"}}
        with patch("browser.submitter.OracleManualEntry", return_value=entry):
            submitter._execute_wizard_steps(
                4, "Travel", SubmissionPayload("Travel", "Manager", manual_lines=[MILEAGE]), {},
            )
        self.assertEqual(submitter.wait_for_wizard_next_enabled_and_click.call_count, 1)
        submitter._attach_receipts_step6.assert_called_once()

    def test_review_policy_errors_are_surfaced_in_result(self):
        submitter = self.submitter()
        submitter._oracle_validation_errors.side_effect = [["Employer policy rejected this report."], []]
        summary = {"manual_expenses": {"entered": [CASH.id], "warnings": [], "oracle_amounts": {CASH.id: CASH.amount}}}
        submitter._execute_wizard_steps(
            6, "Travel", SubmissionPayload("Travel", "Manager", manual_lines=[CASH]), summary,
        )
        self.assertTrue(any("Employer policy" in w for w in summary["manual_expenses"]["warnings"]))

    def test_resume_past_step4_requires_verifying_the_selected_manual_expenses(self):
        submitter = self.submitter()
        with patch("browser.submitter.OracleManualEntry") as entry:
            with self.assertRaisesRegex(RuntimeError, "Return to Cash and Other Expenses"):
                submitter._execute_wizard_steps(
                    5, "Travel", SubmissionPayload("Travel", "Manager", manual_lines=[MILEAGE]), {},
                )
        entry.assert_not_called()
        submitter.wait_for_wizard_next_enabled_and_click.assert_not_called()

    def test_uncertain_cleanup_is_not_automatically_retried(self):
        submitter = self.submitter()
        submitter._reconnect_to_cdp = Mock(return_value=True)
        submitter._detach_playwright = Mock()
        submitter._execute_wizard_steps = Mock(side_effect=ManualCleanupError("Review partial row"))
        with self.assertRaises(ManualCleanupError):
            submitter.submit(
                "https://oracle.example.test", SubmissionPayload("Travel", "Manager"),
                resume_cdp_url="http://127.0.0.1:12345",
            )
        submitter._execute_wizard_steps.assert_called_once()
        submitter._detach_playwright.assert_called_once()


if __name__ == "__main__":
    unittest.main()
