"""Browser smoke test with isolated storage; never connects to Oracle or a keychain."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from playwright.sync_api import expect, sync_playwright


_SERVER = """
import sys
from pathlib import Path
from threading import Event
import web.env_paths
web.env_paths.user_data_dir = lambda: Path(sys.argv[1])
import portal_expense_types
portal_expense_types.get_expense_type_options = lambda: ["Parking", "Meals"]
import web.app as module
from browser.reliability import OracleDraftOption, OracleDraftReview
from web.service import ExpenseService, ReportReadiness
from web.exchange_rates import UsdReferenceRates
module.svc = ExpenseService(Path(sys.argv[1]))
module.manual_expenses = module.svc.manual_expenses
module.load_usd_reference_rates = lambda day: UsdReferenceRates({})
module.svc.create_expense_report_group("Travel")
module.svc.credentials_ready = lambda: True
empty_card_selection = Event()
module.svc.get_report_readiness = lambda rid: ReportReadiness() if empty_card_selection.is_set() else ReportReadiness(
    ready=True, submittable=True, total_lines=1, submittable_lines=1,
    matched=1, approved=1, classified=1, with_receipt=1)
module.svc.prepare_report_for_submission = lambda rid: {"approved": 1, "total": 1}
module._schedule_keychain_consent_if_needed = lambda: None
module._launch_splash = lambda: None
submission_released = Event()
@module.app.post("/test/release-submission")
def release_submission():
    submission_released.set()

@module.app.post("/test/no-card-charges")
def no_card_charges():
    empty_card_selection.set()
    for group in module.svc.get_expense_report_groups():
        module.svc.delete_expense_report_group(group.id)

def fake_submission(rid, *, on_status, include_cash, include_mileage, oracle_report_number, oracle_report_name,
                    start_new_draft, **kwargs):
    on_status(f"Submission options: cash={include_cash}, mileage={include_mileage}")
    if kwargs.get("manual_only"):
        on_status(f"Manual-only options: cash={include_cash}, mileage={include_mileage}")
    if oracle_report_number:
        on_status(f"Selected Oracle report: {oracle_report_number}")
    if oracle_report_name:
        on_status(f"Requested Oracle name: {oracle_report_name}")
    if start_new_draft:
        on_status("Starting a new Oracle draft")
    if oracle_report_name == "Review drafts":
        chosen = kwargs["choose_draft"](OracleDraftReview("Previous expenses", (
            OracleDraftOption("IE100", "Office supplies", ("Status: Saved",)),
            OracleDraftOption("IE103", "Workshop trip", ("Status: Withdrawn", "Total (USD): 52.40")),
        )))
        on_status(f"Selected from Oracle draft list: {chosen}")
    if not submission_released.wait(10):
        raise TimeoutError("Test did not release the report submission")
    if oracle_report_number == "IE109":
        return {"submitted": True, "oracle_report_number": "IE109"}
    return {"manual_expenses": {"entered": [], "warnings": []}}
module.svc.run_submission = fake_submission
module.svc.get_settings = lambda: {"oracle_login_saved": True}
module.ui.run(host="127.0.0.1", port=int(sys.argv[2]), show=False, reload=False)
"""


def _confirm_vpn_on(page):
    dialog = page.get_by_role("dialog", name="Turn VPN on")
    dialog.get_by_role("button", name="VPN is on", exact=True).click()
    expect(dialog).to_be_hidden()


class ManualExpenseBrowserTests(unittest.TestCase):
    def test_manual_ui_and_credit_card_guard(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            with open(Path(temp) / "server.log", "w+") as log:
                server = subprocess.Popen(
                    [sys.executable, "-c", _SERVER, temp, str(port)], cwd=root,
                    env={**os.environ, "PYTHONPATH": str(root)}, stdout=log, stderr=log,
                )
                try:
                    base = f"http://127.0.0.1:{port}"
                    for _ in range(100):
                        if server.poll() is not None:
                            log.seek(0)
                            self.fail(log.read())
                        try:
                            with urllib.request.urlopen(base + "/cash", timeout=1) as response:
                                self.assertEqual(response.status, 200)
                            break
                        except (urllib.error.URLError, TimeoutError):
                            time.sleep(0.1)
                    else:
                        log.flush()
                        log.seek(0)
                        self.fail(f"Isolated UI server did not become ready:\n{log.read()}")
                    with sync_playwright() as pw:
                        browser = pw.chromium.launch(headless=True)
                        page = browser.new_page(viewport={"width": 1280, "height": 900})
                        # The UI's existing external font resources aren't needed for this test.
                        page.route("**/*", lambda route: route.continue_()
                                   if route.request.url.startswith(base) else route.abort())
                        errors = []
                        page.on("pageerror", lambda exc: errors.append(str(exc)))
                        page.goto(base + "/submit")
                        header = page.locator(".report-header-bar")
                        header.get_by_role("combobox").click()
                        page.get_by_role("option", name="Travel (0 items)", exact=True).click()
                        expect(page.get_by_text("Travel", exact=True)).to_be_visible()
                        named_submit_url = page.url
                        banner = page.get_by_role("region", name="Background activity")
                        terminal = page.locator("#terminal-content")
                        credit_only = terminal.get_by_text("Submission options: cash=False, mileage=False", exact=True)
                        page.get_by_role("button", name="Submit Report", exact=True).click()
                        vpn_dialog = page.get_by_role("dialog", name="Turn VPN on")
                        expect(vpn_dialog).to_be_visible()
                        vpn_dialog.get_by_role("button", name="Cancel", exact=True).click()
                        expect(vpn_dialog).to_be_hidden()
                        expect(banner).to_be_hidden()
                        expect(credit_only).to_have_count(0)
                        page.get_by_role("button", name="Submit Report", exact=True).click()
                        _confirm_vpn_on(page)
                        expect(banner.get_by_role("status")).to_contain_text("Report Submission")
                        expect(banner.get_by_role("progressbar")).to_be_visible()
                        expect(credit_only).to_have_count(1)
                        expect(page.get_by_role("checkbox", name="Include cash expenses", exact=True)).to_have_count(0)
                        self.assertTrue(page.request.post(base + "/test/release-submission").ok)
                        expect(banner).to_be_hidden()
                        expect(terminal).to_contain_text("Report Submission complete")

                        page.goto(base + "/cash")
                        expect(page.locator('a[href="/mileage"]')).to_be_visible()
                        page.get_by_role("button", name="Add cash transaction").click()
                        dialog = page.get_by_role("dialog")
                        dialog.get_by_role("button", name="Save draft").click()
                        expect(page.get_by_text("Enter a description / business purpose.", exact=True)).to_be_visible()
                        dialog.get_by_label("Description / business purpose").fill("Client parking")
                        dialog.get_by_label("Merchant / payee").fill("City parking")
                        dialog.get_by_label("Amount", exact=True).fill("12.50")
                        dialog.get_by_label("Expense type").click()
                        page.get_by_role("option", name="Parking", exact=True).click()
                        dialog.get_by_label("Expense report").click()
                        page.get_by_role("option", name="Travel", exact=True).click()
                        dialog.get_by_role("button", name="Save draft").click()
                        expect(dialog).not_to_be_visible()
                        expect(page.get_by_text("Client parking", exact=True)).to_be_visible()
                        page.reload()
                        expect(page.get_by_text("Client parking", exact=True)).to_be_visible()
                        page.get_by_role("button", name="Edit", exact=True).click()
                        dialog.get_by_label("Amount", exact=True).fill("15")
                        dialog.get_by_role("button", name="Save draft").click()
                        expect(page.get_by_text("USD 15.00", exact=False)).to_be_visible()
                        page.get_by_role("button", name="Edit", exact=True).click()
                        dialog.get_by_label("Currency", exact=True).fill("EUR")
                        dialog.get_by_role("button", name="Save draft").click()
                        expect(page.get_by_text(
                            "Enter an exchange rate in USD per 1 receipt currency.", exact=True,
                        )).to_be_visible()
                        dialog.get_by_label("Exchange rate (USD per 1 receipt currency)", exact=True).fill("1.25")
                        dialog.get_by_role("button", name="Save draft").click()
                        expect(page.get_by_text("EUR 15.00", exact=False)).to_be_visible()

                        page.locator('a[href="/mileage"]').click()
                        page.get_by_role("button", name="Add mileage transaction").click()
                        dialog.get_by_label("Date", exact=True).fill("2026-06-30")
                        dialog.get_by_label("Miles", exact=True).fill("10")
                        dialog.get_by_label("Description / business purpose").fill("Client visit")
                        expect(dialog.get_by_text("USD 0.725 / mile x 10 miles = USD 7.25", exact=True)).to_be_visible()
                        dialog.get_by_label("Date", exact=True).fill("2026-07-01")
                        expect(dialog.get_by_text("USD 0.76 / mile x 10 miles = USD 7.60", exact=True)).to_be_visible()
                        dialog.get_by_role("button", name="Save draft").click()
                        expect(page.get_by_text("10 miles x USD 0.76 / mile (IRS estimate)", exact=True)).to_be_visible()

                        page.goto(base + "/matching")
                        table = page.get_by_role("region", name="Matches table")
                        expect(table.get_by_text("Cash draft", exact=True)).to_be_visible()
                        table.get_by_text("Mileage draft", exact=True).click()
                        expect(page.get_by_text("Mileage draft · Unassigned", exact=True)).to_be_visible()
                        expect(page.get_by_text(
                            "Suggested description: Client visit (10 miles)", exact=True,
                        )).to_be_visible()

                        page.goto(base + "/mileage")
                        page.get_by_role("button", name="Edit", exact=True).click()
                        dialog.get_by_label("Expense report").click()
                        page.get_by_role("option", name="Travel", exact=True).click()
                        dialog.get_by_role("button", name="Save draft").click()
                        expect(dialog).to_be_hidden()

                        page.goto(named_submit_url)
                        expect(page.get_by_text("2 cash and mileage draft(s)", exact=True)).to_be_visible()
                        cash_box = page.get_by_role("checkbox", name="Include cash expenses", exact=True)
                        mileage_box = page.get_by_role("checkbox", name="Include mileage expenses", exact=True)
                        expect(cash_box).to_be_checked()
                        expect(mileage_box).to_be_checked()
                        page.get_by_role("button", name="Submit Report", exact=True).click()
                        expect(vpn_dialog).to_contain_text("Cash drafts: 1. Mileage drafts: 1.")
                        _confirm_vpn_on(page)
                        expect(terminal.get_by_text("Submission options: cash=True, mileage=True", exact=True)).to_have_count(1)
                        expect(banner).to_be_hidden()

                        cash_box.click()
                        mileage_box.click()
                        page.get_by_text("Reopen a specific Oracle draft", exact=True).click()
                        page.get_by_role("textbox", name="Oracle report number").fill("IE101")
                        page.get_by_role("button", name="Submit Report", exact=True).click()
                        _confirm_vpn_on(page)
                        expect(credit_only).to_have_count(2)
                        expect(terminal).to_contain_text("Selected Oracle report: IE101")

                        for cash, mileage in ((True, False), (False, True)):
                            page.goto(named_submit_url)
                            for checkbox, enabled in ((cash_box, cash), (mileage_box, mileage)):
                                if not enabled:
                                    checkbox.click()
                            page.get_by_role("button", name="Submit Report", exact=True).click()
                            _confirm_vpn_on(page)
                            expect(terminal.get_by_text(
                                f"Submission options: cash={cash}, mileage={mileage}", exact=True,
                            )).to_have_count(1)

                        page.goto(base + "/submit")
                        page.get_by_role("textbox", name="Oracle report name").fill("Customer visits")
                        page.get_by_role("checkbox", name="Start a new Oracle draft").click()
                        page.get_by_role("button", name="Submit Report", exact=True).click()
                        _confirm_vpn_on(page)
                        expect(terminal).to_contain_text("Requested Oracle name: Customer visits")
                        expect(terminal).to_contain_text("Starting a new Oracle draft")
                        expect(page.get_by_role("checkbox", name="Start a new Oracle draft")).not_to_be_checked()

                        page.get_by_role("textbox", name="Oracle report name").fill("Review drafts")
                        page.get_by_role("button", name="Submit Report", exact=True).click()
                        _confirm_vpn_on(page)
                        picker = page.get_by_role("dialog", name="Choose an Oracle draft", exact=True)
                        reopen = picker.get_by_role("button", name="Reopen selected draft", exact=True)
                        expect(reopen).to_be_disabled()
                        picker.get_by_text("Workshop trip · Status: Withdrawn · Total (USD): 52.40 · IE103", exact=True).click()
                        expect(reopen).to_be_enabled()
                        reopen.click()
                        expect(terminal).to_contain_text("Selected from Oracle draft list: IE103")

                        (Path(temp) / "submission_state.json").write_text(json.dumps({
                            "report_id": "", "completed": False, "report_name": "Customer visits - 2026-12-16",
                            "line_selection": {"manual_line_ids": []},
                        }))
                        page.reload()
                        expect(cash_box).not_to_be_checked()
                        expect(mileage_box).not_to_be_checked()
                        page.get_by_text("Reopen a specific Oracle draft", exact=True).click()
                        page.get_by_role("textbox", name="Oracle report number").fill("IE102")
                        page.get_by_role("button", name="Resume Submission", exact=True).click()
                        _confirm_vpn_on(page)
                        expect(terminal).to_contain_text("Selected Oracle report: IE102")

                        page.goto(named_submit_url)
                        page.get_by_text("Reopen a specific Oracle draft", exact=True).click()
                        page.get_by_role("textbox", name="Oracle report number").fill("IE109")
                        page.get_by_role("button", name="Submit Report", exact=True).click()
                        _confirm_vpn_on(page)
                        mark = page.get_by_role("dialog").filter(has_text="Oracle confirmed that IE109 was submitted.")
                        expect(mark.get_by_role("button", name="Mark as Submitted", exact=True)).to_be_visible()
                        mark.get_by_role("button", name="Cancel", exact=True).click()
                        expect(page.get_by_text("Travel", exact=True).first).to_be_visible()

                        (Path(temp) / "submission_state.json").unlink()
                        page.request.post(base + "/test/no-card-charges")
                        page.goto(base + "/submit")
                        expect(page.get_by_text("Previous report unavailable", exact=False).first).to_be_visible()
                        page.get_by_role("button", name="Submit Report", exact=True).click()
                        expect(vpn_dialog).to_contain_text("No card charges will be included.")
                        _confirm_vpn_on(page)
                        expect(terminal).to_contain_text("Manual-only options: cash=True, mileage=True")

                        page.goto(base + "/mileage")
                        page.get_by_role("button", name="Delete", exact=True).click()
                        dialog.get_by_role("button", name="Cancel", exact=True).click()
                        expect(dialog).not_to_be_visible()
                        expect(page.get_by_text("Client visit", exact=True)).to_be_visible()
                        page.get_by_role("button", name="Delete", exact=True).click()
                        dialog.get_by_role("button", name="Delete", exact=True).click()
                        expect(page.get_by_text("No mileage transactions yet. This step is optional.", exact=True)).to_be_visible()
                        page.set_viewport_size({"width": 390, "height": 844})
                        page.get_by_role("button", name="Add mileage transaction").click()
                        expect(dialog.get_by_label("Miles", exact=True)).to_be_visible()
                        self.assertLessEqual(dialog.bounding_box()["width"], 390)
                        self.assertEqual(errors, [])
                        browser.close()
                finally:
                    server.terminate()
                    try:
                        server.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
