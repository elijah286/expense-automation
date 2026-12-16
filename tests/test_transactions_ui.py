"""Exercise transaction selection and report assignment in Chromium with synthetic rows."""

from contextlib import contextmanager
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


_SERVER = """
import sys
from pathlib import Path
from threading import Event
import web.env_paths
app_dir = Path(sys.argv[1])
web.env_paths.user_data_dir = lambda: app_dir
from expense_lines_cache import load_expense_lines_cache, reconcile_scraped_transactions, save_expense_lines_cache
from web import app as module
from web.service import ExpenseService

module.svc = ExpenseService(app_dir)
module.svc.credentials_ready = lambda: True
module._schedule_keychain_consent_if_needed = lambda: None
module._launch_splash = lambda: None
save_expense_lines_cache(app_dir, [
    {"line_id": str(i), "merchant_name": merchant, "amount": "10.00"}
    for i, merchant in enumerate((
        "Delta Trip", "Bravo Trip", "Charlie Shop", "Alpha Cafe", "Echo Trip", "Foxtrot Trip",
        *(f"Card charge {i:02d}" for i in range(int(sys.argv[3]))),
    ))
])
scrape_window = None
scrape_gates = {stage: Event() for stage in ("portal", "signed-in", "complete")}

@module.app.get("/test/scrape-window")
def window_bounds():
    return scrape_window.bounds._asdict() if scrape_window and scrape_window.bounds else None

@module.app.post("/test/scrape/{stage}")
def advance_scrape(stage: str):
    scrape_gates[stage].set()

def wait_for_gate(gate):
    if not gate.wait(10):
        raise TimeoutError("The test did not advance the scrape")

def scrape(*, confirm_legacy_scope, on_status, browser_window, **kwargs):
    global scrape_window
    scrape_window = browser_window
    wait_for_gate(scrape_gates["portal"])
    on_status("[LOGIN_REQUIRED] Waiting for Oracle sign-in")
    wait_for_gate(browser_window.focus_requested)
    wait_for_gate(scrape_gates["signed-in"])
    on_status("[AUTOMATING] Reading Oracle transactions")
    wait_for_gate(scrape_gates["complete"])
    lines, _ = load_expense_lines_cache(app_dir)
    return reconcile_scraped_transactions(
        app_dir, [lines[0], {"merchant_name": "New charge", "amount": "15.00"}],
        oracle_scope="synthetic-scope", confirm_legacy_scope=confirm_legacy_scope,
    )
module.svc.run_scrape = scrape

@module.app.post("/test/submission")
def submission_fixture():
    from PIL import Image
    from expense_lines_cache import save_analyses_snapshot, save_receipt_line_matches
    from persistence.atomic_json import atomic_write_json
    svc = module.svc
    group = svc.create_expense_report_group("Test report")
    rows = [{"line_id": str(i), "merchant_name": merchant, "amount": amount,
             "currency": "USD", "transaction_date": "2026-09-10"}
            for i, (merchant, amount) in enumerate([("Players Restaurant", "5.00"), ("Uber Trip", "12.00"),
                                                   ("Southwest", "69.00")])]
    save_expense_lines_cache(app_dir, rows)
    svc.assign_transactions_to_report(["0", "1", "2"], group.id)
    atomic_write_json(svc._settings_path(), {"portal_expense_types": ["Meals", "Airfare", "Transportation"]})
    path = str(app_dir / "dinner.png")
    Image.new("RGB", (80, 100), "white").save(path)
    save_analyses_snapshot(app_dir, [{"source_file": path, "vendor": "Hotel Dining",
                                     "total_amount": 5.0, "currency": "USD", "receipt_date": "2026-09-10"}])
    proposal = {"decision": "review", "reason": "Check seller", "review_receipts": [path],
                "suggestion_scores": {path: 66}, "suggestion_details": {"source_file": path,
                "suggested_expense_type": "Meals"}}
    save_receipt_line_matches(app_dir, {"0": proposal, "2": proposal})
    svc.mark_receipt_missing("1")
    svc.get_settings = lambda: {"oracle_login_saved": True}
    svc.run_submission = lambda *args, **kwargs: {"submitted": False}
    return group.id

@module.app.post("/test/unassigned-submission")
def unassigned_submission_fixture(review: bool = False, pause: bool = False):
    from browser.submitter import ReportSubmitter
    from persistence.atomic_json import atomic_write_json

    svc = module.svc
    atomic_write_json(svc._settings_path(), {
        "legacy_url": "https://oracle.example.test", "approver": "Manager",
        "portal_expense_types": ["Meals"],
    })
    for lid in ("0", "3"):
        svc.update_transaction_details(lid, expense_type="Meals")
        svc.mark_receipt_missing(lid)
    svc.get_settings = lambda: {"oracle_login_saved": True}

    def submit(self, url, payload, **kwargs):
        if pause:
            self._request_recovery("Report wizard", RuntimeError(
                "Step 2: selected 45/48 transactions; expected all report lines to be selected before proceeding.\\n"
                "Step 2 diagnostics:\\ntargets_total=48\\n" + "row_sample=<sample>\\n" * 40
            ))
        if review:
            from browser.reliability import CardSelectionReview, OracleOperationCancelled
            if not payload.confirm_partial(CardSelectionReview(1, 2, ("Alpha Cafe · 10.00 USD",))):
                raise OracleOperationCancelled()
            payload.lines = payload.lines[:1]
        self.set_status("Oracle received: " + ", ".join(line.merchant_name for line in payload.lines))
        return {"submitted": False}

    ReportSubmitter.submit = submit

@module.ui.page("/test/vendor-memory")
def test_vendor_memory():
    from web.vendor_memory_ui import vendor_memory_settings
    from persistence.atomic_json import atomic_write_json
    svc = module.svc
    atomic_write_json(svc._settings_path(), {"portal_expense_types": ["Meals", "Hotel", "Training"]})
    svc.update_transaction_details("3", expense_type="Meals")
    vendor_memory_settings(svc)

@module.app.get("/test/approved")
def confirmed():
    from expense_lines_cache import load_approved_matches
    return sorted(load_approved_matches(app_dir))

module.ui.run(host="127.0.0.1", port=int(sys.argv[2]), show=False, reload=False)
"""


def _transaction_row(page, merchant):
    return page.get_by_text(merchant, exact=True).locator("xpath=../..")


class TransactionsBrowserTests(unittest.TestCase):
    @contextmanager
    def _transactions_page(self, *, extra_transactions=0):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            base = f"http://127.0.0.1:{port}"
            url = f"{base}/transactions"
            with open(Path(temp) / "server.log", "w+") as log:
                server = subprocess.Popen(
                    [sys.executable, "-c", _SERVER, temp, str(port), str(extra_transactions)],
                    cwd=root, stdout=log, stderr=log,
                    env={**os.environ, "HOME": temp, "USERPROFILE": temp},
                )
                try:
                    for _ in range(100):
                        if server.poll() is not None:
                            log.seek(0)
                            self.fail(log.read())
                        try:
                            with urllib.request.urlopen(url, timeout=1):
                                break
                        except (urllib.error.URLError, TimeoutError):
                            time.sleep(0.1)
                    else:
                        log.seek(0)
                        self.fail(f"Isolated Transactions server did not start:\n{log.read()}")

                    with sync_playwright() as pw:
                        browser = pw.chromium.launch(headless=True)
                        page = browser.new_page(base_url=base, viewport={"width": 1440, "height": 1000})
                        page.route("**/*", lambda route: route.continue_()
                                   if route.request.url.startswith(f"{base}/") else route.abort())
                        page.goto(url)
                        page.wait_for_function("window.did_handshake === true")
                        yield page
                        browser.close()
                finally:
                    server.terminate()
                    server.wait(timeout=10)

    def test_vendor_memory_editor(self):
        with self._transactions_page() as page:
            page.goto("/test/vendor-memory")
            page.set_default_timeout(4000)
            page.wait_for_function("window.did_handshake === true")
            def click(name):
                page.get_by_role("button", name=name, exact=True).last.click(timeout=4000)

            click("Manage vendor memory")
            search = page.get_by_label("Search vendors", exact=True)
            search.fill("unrelated")
            expect(page.get_by_text("No matching vendors.")).to_be_visible()
            search.fill("Alpha")
            click("Review")
            page.locator(".q-select").filter(has_text="Default expense type").last.click()
            page.get_by_role("option", name="Training").click()
            click("Save default")
            expect(page.get_by_text("Default Training", exact=False)).to_be_visible()
            click("Review")
            click("Correct")
            page.locator(".q-select").filter(has_text="Correct expense type").last.click()
            page.get_by_role("option", name="Hotel").click()
            click("Save correction")
            expect(page.get_by_text("Memory corrected.", exact=True)).to_be_visible()
            click("Review")
            expect(page.get_by_text("1 Hotel", exact=True)).to_be_visible()
            click("Close vendor")
            click("Rebuild memory")
            expect(page.get_by_text("1 purchase · Hotel · Default Training", exact=True)).to_be_visible()
            page.set_viewport_size({"width": 390, "height": 680})
            click("Review")
            click("Forget vendor")
            click("Confirm forget")
            expect(page.get_by_text("No matching vendors.")).to_be_visible()
            click("Rebuild memory")
            expect(page.get_by_text("No matching vendors.")).to_be_visible()

    def test_completed_scrape_preserves_unseen_charges_and_offers_review(self):
        with self._transactions_page() as page:
            banner = page.get_by_role("region", name="Background activity")
            status = banner.get_by_role("status")
            feedback = page.locator(".page-container").get_by_role("status")
            expect(banner).to_be_hidden()
            page.evaluate("""() => {
                for (const [object, entries] of [
                    [window, {screenX: -1480, screenY: 0, outerWidth: 1240, outerHeight: 820}],
                    [screen, {availLeft: -1600, availTop: -100, availWidth: 1600, availHeight: 1000}],
                ]) {
                    for (const [key, value] of Object.entries(entries)) {
                        Object.defineProperty(object, key, {value});
                    }
                }
            }""")
            scrape = page.get_by_role("button", name="Scrape Transactions", exact=True)
            scrape.click()
            notice = page.get_by_role("dialog", name="Turn VPN on")
            expect(notice.get_by_text("Your previous import was not linked to an Oracle account", exact=False)).to_be_visible()
            expect(notice.get_by_text("Sign in to Oracle in the browser window", exact=False)).to_be_visible()
            notice.get_by_role("button", name="VPN is on", exact=True).click()

            opening = feedback.filter(has_text="Opening Chromium for Oracle")
            expect(opening.get_by_text("A bouncing or flashing icon", exact=False)).to_be_visible()
            expect(status).to_contain_text("Opening Chromium for Oracle")
            expect(banner.get_by_role("progressbar")).to_be_visible()
            self.assertTrue(banner.get_by_role("progressbar").evaluate("(bar) => bar.matches(':indeterminate')"))
            expect(scrape).to_be_disabled()
            expect(page.get_by_role("button", name="Show Chromium")).to_be_hidden()
            bounds = page.request.get("/test/scrape-window").json()
            self.assertEqual(bounds, {"left": -908, "top": 0, "width": 896, "height": 800})

            self.assertTrue(page.request.post("/test/scrape/portal").ok)
            signin = feedback.filter(has_text="Waiting for Oracle sign-in")
            expect(signin.get_by_text("two-factor verification", exact=False)).to_be_visible()
            expect(signin.get_by_text("The scrape continues automatically", exact=False)).to_be_visible()
            expect(status).to_contain_text("Waiting for Oracle sign-in")
            page.get_by_role("button", name="Show Chromium").click()
            self.assertTrue(page.request.post("/test/scrape/signed-in").ok)
            expect(feedback.filter(has_text="Scraping Oracle transactions")).to_be_visible()
            expect(status).to_contain_text("Scraping Oracle transactions")
            expect(page.get_by_role("button", name="Show Chromium")).to_be_hidden()
            self.assertTrue(page.request.post("/test/scrape/complete").ok)

            summary = page.get_by_role("dialog").filter(has_text="Scrape Complete")
            expect(summary.get_by_text("6 preserved · 1 added", exact=True)).to_be_visible()
            expect(feedback.filter(has_text="Scraping Oracle transactions")).to_be_hidden()
            expect(banner).to_be_hidden()
            expect(summary.get_by_text("5 not seen on this scrape", exact=False)).to_be_visible()
            summary.get_by_role("link", name="Review transactions").click()
            expect(page.get_by_text("Not seen on last scrape", exact=True)).to_have_count(5)
            expect(_transaction_row(page, "Alpha Cafe")).to_be_visible()
            expect(page.get_by_text("Delta Trip", exact=True)).to_have_count(0)
            page.get_by_role("checkbox", name="Check in Oracle").click()
            expect(_transaction_row(page, "New charge")).to_be_visible()
            expect(_transaction_row(page, "Delta Trip")).to_be_visible()

    def test_shift_click_uses_visible_order_and_keeps_other_selections(self):
        with self._transactions_page() as page:
            def checkbox(merchant):
                return _transaction_row(page, merchant).get_by_role("checkbox")

            table = page.get_by_role("region", name="Transactions table")
            table.get_by_text("Merchant", exact=True).click()
            expect(table.get_by_text("Merchant ▲", exact=True)).to_be_visible()
            checkbox("Alpha Cafe").click()
            checkbox("Echo Trip").click()
            checkbox("Bravo Trip").press("Space")
            expect(page.get_by_text("3 selected", exact=True)).to_be_visible()
            checkbox("Echo Trip").click(modifiers=["Shift"])
            expect(page.get_by_text("5 selected", exact=True)).to_be_visible()
            for merchant in ("Alpha Cafe", "Bravo Trip", "Charlie Shop", "Delta Trip", "Echo Trip"):
                expect(checkbox(merchant)).to_be_checked()
            expect(checkbox("Foxtrot Trip")).not_to_be_checked()

            page.get_by_role("group", name="Transaction selection").get_by_role(
                "button", name="Clear selection",
            ).click()
            search = page.get_by_placeholder("Search transactions…")
            search.fill("Trip")
            expect(page.get_by_text("4 of 6 transactions", exact=True)).to_be_visible()
            checkbox("Foxtrot Trip").click(modifiers=["Shift"])
            expect(page.get_by_text("1 selected", exact=True)).to_be_visible()
            checkbox("Bravo Trip").click(modifiers=["Shift"])
            expect(page.get_by_text("4 selected", exact=True)).to_be_visible()
            expect(page.get_by_role("checkbox").first).to_be_checked()
            search.fill("")
            expect(checkbox("Charlie Shop")).not_to_be_checked()
            expect(checkbox("Alpha Cafe")).not_to_be_checked()

            select_all = page.get_by_role("checkbox").first
            select_all.click()
            expect(page.get_by_text("6 selected", exact=True)).to_be_visible()
            select_all.click()
            expect(page.get_by_text("6 selected", exact=True)).to_have_count(0)
            expect(checkbox("Bravo Trip")).not_to_be_checked()

    def test_submit_uses_matching_receipt_without_another_review_step(self):
        with self._transactions_page() as page:
            report = page.request.post("/test/submission").json()
            page.goto(f"/matching?report={report}&line=1")
            rail = page.locator(".detail-side-drawer")
            expense_type = rail.get_by_role("combobox", name="Expense type")
            expect(expense_type).to_have_value("Transportation")
            expense_type.click()
            page.get_by_role("option", name="Meals", exact=True).click()
            save = rail.get_by_role("button", name="Save details", exact=True)
            save.click()
            expect(save).to_be_disabled()
            page.reload()
            expect(expense_type).to_have_value("Meals")
            page.goto(f"/submit?report={report}")
            expect(page.get_by_text("No receipt matched")).to_have_count(0)
            expect(page.get_by_text("Receipt amount differs", exact=False)).to_be_visible()
            expect(page.get_by_role("button", name=re.compile("Mark .*missing", re.I))).to_have_count(0)
            self.assertEqual(page.request.get("/test/approved").json(), [])
            page.get_by_role("button", name="Submit 2 Ready", exact=True).click()
            page.get_by_role("button", name="VPN is on", exact=True).click()
            expect(page.get_by_text("receipt(s) approved", exact=False)).to_be_visible()
            self.assertEqual(page.request.get("/test/approved").json(), ["0"])

    def test_column_changes_preserve_selection_and_survive_sorting(self):
        with self._transactions_page() as page:
            table = page.get_by_role("region", name="Transactions table")
            chosen = _transaction_row(page, "Delta Trip").get_by_role("checkbox")
            chosen.click()
            page.get_by_role("button", name="Columns for Transactions").click()
            page.get_by_role("checkbox", name="Report", exact=True).uncheck()
            expect(table.get_by_text("Report", exact=True)).to_be_hidden()
            expect(table.get_by_role("combobox")).to_have_count(0)
            page.keyboard.press("Escape")
            expect(chosen).to_be_checked()

            grip = table.get_by_role("separator", name="Resize Merchant column")
            header = table.locator('.ea-column-head [data-ea-column="merchant"]')
            width = round(header.bounding_box()["width"]) + 16
            grip.press("ArrowRight")
            expect(grip).to_have_attribute("aria-valuenow", str(width))
            table.get_by_text("Merchant", exact=True).click()
            expect(table.get_by_text("Merchant ▲", exact=True)).to_be_visible()
            expect(grip).to_have_attribute("aria-valuenow", str(width))
            expect(chosen).to_be_checked()
            expect(table.get_by_text("Report", exact=True)).to_be_hidden()

    def test_select_and_clear_transactions_without_moving_the_table(self):
        with self._transactions_page(extra_transactions=24) as page:
            page.set_viewport_size({"width": 900, "height": 700})
            table = page.get_by_role("region", name="Transactions table")
            select_all = table.get_by_role("checkbox", name="Select all transactions")
            row = _transaction_row(page, "Delta Trip")
            row.evaluate("node => window.scrollBy(0, node.getBoundingClientRect().top - 360)")
            row_y = row.bounding_box()["y"]
            table_id = table.get_attribute("id")
            scroll_y = page.evaluate("scrollY")
            self.assertGreater(scroll_y, 0)
            toolbar = page.get_by_role("group", name="Transaction selection")

            select_all.click()
            expect(toolbar).to_contain_text("30 selected")
            expect(row.get_by_role("checkbox")).to_be_checked()
            self.assertEqual(table.get_attribute("id"), table_id)
            self.assertAlmostEqual(row.bounding_box()["y"], row_y, delta=2)
            self.assertAlmostEqual(page.evaluate("scrollY"), scroll_y, delta=2)

            row = _transaction_row(page, "Card charge 14")
            row.evaluate("node => window.scrollBy(0, node.getBoundingClientRect().top - 360)")
            row_y = row.bounding_box()["y"]
            scroll_y = page.evaluate("scrollY")
            self.assertGreater(scroll_y, 1000)
            clear = toolbar.get_by_role("button", name="Clear selection")
            header = page.locator(".report-header-bar").bounding_box()
            self.assertGreaterEqual(clear.bounding_box()["y"] + 1, header["y"] + header["height"])
            clear.click()
            expect(toolbar).to_be_hidden()
            expect(row.get_by_role("checkbox")).not_to_be_checked()
            self.assertEqual(table.get_attribute("id"), table_id)
            self.assertAlmostEqual(row.bounding_box()["y"], row_y, delta=2)
            self.assertAlmostEqual(page.evaluate("scrollY"), scroll_y, delta=2)

    def test_new_report_and_assignment_counts_appear_in_header_without_reload(self):
        with self._transactions_page() as page:
            search = page.get_by_placeholder("Search transactions…")
            search.fill("Trip")
            expect(page.get_by_text("4 of 6 transactions", exact=True)).to_be_visible()
            for merchant in ("Delta Trip", "Bravo Trip", "Echo Trip"):
                _transaction_row(page, merchant).get_by_role("checkbox").click()

            page.get_by_role("group", name="Transaction selection").get_by_role("combobox").click()
            page.get_by_role("option", name="+ New Report", exact=True).click()
            dialog = page.get_by_role("dialog")
            dialog.get_by_label("Report name").fill("Q4")
            dialog.get_by_text("Create", exact=True).click()
            expect(_transaction_row(page, "Delta Trip").get_by_text("Q4", exact=True)).to_be_visible()
            expect(search).to_have_value("Trip")

            header = page.locator(".report-header-bar")
            header.get_by_role("combobox").click()
            q4 = page.get_by_role("option", name="Q4 (3 items)", exact=True)
            expect(q4).to_be_visible()
            expect(page.get_by_role("option", name="Uncategorized (3 items)", exact=True)).to_be_visible()
            q4.click()
            expect(page.get_by_text("3 of 6 transactions", exact=True)).to_be_visible()
            expect(page.get_by_text("Foxtrot Trip", exact=True)).to_have_count(0)

            _transaction_row(page, "Delta Trip").get_by_role("combobox").click()
            page.get_by_role("option", name="—", exact=True).click()
            expect(page.get_by_text("2 of 6 transactions", exact=True)).to_be_visible()
            expect(header.get_by_text("Q4 (2 items)", exact=True)).to_be_visible()
            header.get_by_role("combobox").click()
            expect(page.get_by_role("option", name="Uncategorized (4 items)", exact=True)).to_be_visible()

            page.goto("/submit")
            expect(page.get_by_text("6 lines", exact=True)).to_be_visible()
            header.get_by_role("combobox").click()
            page.get_by_role("option", name="Uncategorized (4 items)", exact=True).click()
            expect(page.get_by_text("4 lines", exact=True)).to_be_visible()
            expect(page.get_by_role("cell", name="Bravo Trip", exact=True)).to_have_count(0)
            header.get_by_role("combobox").click()
            page.get_by_role("option", name="All (no filter)", exact=True).click()
            expect(page).to_have_url(re.compile(r"/submit$"))
            expect(page.get_by_text("6 lines", exact=True)).to_be_visible()
            header.get_by_role("combobox").click()
            page.get_by_role("option", name="Q4 (2 items)", exact=True).click()
            expect(page.get_by_text("2 lines", exact=True)).to_be_visible()
            page.get_by_role("button", name="Columns for Items needing attention").click()
            page.get_by_role("checkbox", name="Issue", exact=True).uncheck()
            expect(page.get_by_role("cell", name="No receipt matched")).to_have_count(0)
            page.keyboard.press("Escape")
            page.get_by_role("cell", name="Bravo Trip", exact=True).click()
            expect(page).to_have_url(re.compile(r"/matching\?.*line=1"))

    def test_oracle_pause_summarizes_errors_and_keeps_the_full_log(self):
        with self._transactions_page() as page:
            self.assertTrue(page.request.post("/test/unassigned-submission?pause=true").ok)
            page.goto("/submit")
            page.get_by_role("button", name="Submit 2 Ready", exact=True).click()
            page.get_by_role("button", name="VPN is on", exact=True).click()
            panel = page.get_by_role("region", name="Activity updates")
            dialog = page.get_by_role("dialog", name="Oracle automation paused")
            title = "Oracle matched 45 of 48 requested charges."
            expect(dialog.get_by_text(title, exact=True)).to_be_visible()
            expect(dialog).not_to_contain_text("targets_total")
            expect(page.get_by_role("region", name="Background activity")).to_contain_text(title)
            row = panel.locator(".terminal-error")
            expect(row.get_by_text(title, exact=True)).to_be_visible()
            expect(row).to_contain_text("Check the card account")
            details = row.locator(".terminal-original")
            expect(details).to_be_hidden()
            self.assertNotIn("targets_total", row.inner_text())
            self.assertLess(row.bounding_box()["height"], 130)
            page.evaluate("""Object.defineProperty(navigator, "clipboard", {
                configurable: true, value: {writeText: async text => { window.copiedActivity = text; }},
            })""")
            copy = row.get_by_role("button", name="Copy activity update")
            copy.press("Enter")
            page.wait_for_function("window.copiedActivity?.includes('targets_total=48')")
            original = details.text_content()
            self.assertTrue(page.evaluate("window.copiedActivity").endswith("ERROR  " + original))
            disclosure = row.get_by_text("Technical details", exact=True)
            disclosure.press("Enter")
            expect(details).to_be_visible()
            expect(details).to_be_in_viewport()
            expect(details).to_contain_text("<sample>")
            expect(row.locator("sample")).to_have_count(0)
            disclosure.press("Enter")
            expect(details).to_be_hidden()
            page.set_viewport_size({"width": 420, "height": 760})
            page.goto("/history?terminal=open")
            expect(dialog.get_by_text(title, exact=True)).to_be_visible()
            expect(details).to_be_hidden()
            expect(row.get_by_text(title, exact=True)).to_be_visible()
            self.assertTrue(panel.evaluate("el => el.scrollWidth <= el.clientWidth"))
            page.evaluate("""Object.defineProperty(navigator, "clipboard", {
                configurable: true, value: {writeText: async text => { window.copiedActivity = text; }},
            })""")
            page.get_by_role("button", name="Copy log").press("Enter")
            page.wait_for_function("window.copiedActivity?.includes('targets_total=48')")
            copied = page.evaluate("window.copiedActivity")
            self.assertIn(original, copied)
            self.assertNotIn("Technical details", copied)
            dialog.get_by_role("button", name="Try Again").click()
            expect(panel).to_contain_text("Report Submission complete")

    def test_review_card_exclusions_before_continuing_with_a_partial_draft(self):
        with self._transactions_page() as page:
            self.assertTrue(page.request.post("/test/unassigned-submission?review=true").ok)
            page.goto("/submit")
            page.get_by_role("button", name="Submit 2 Ready", exact=True).click()
            page.get_by_role("button", name="VPN is on", exact=True).click()
            dialog = page.get_by_role("dialog", name="Review card selection")
            expect(dialog.get_by_text("Alpha Cafe · 10.00 USD")).to_be_visible()
            expect(dialog.get_by_role("button", name="Try Again")).to_have_count(0)
            dialog.get_by_role("button", name="Continue with 1 matched").click()
            expect(page.locator("#terminal-content").get_by_text("Oracle received: Delta Trip", exact=True)).to_have_count(1)

    def test_submit_without_saved_reports(self):
        with self._transactions_page() as page:
            self.assertTrue(page.request.post("/test/unassigned-submission").ok)
            page.goto("/submit")
            submit = page.get_by_role("button", name="Submit 2 Ready", exact=True)
            expect(submit).to_be_enabled()

            header = page.locator(".report-header-bar")
            header.get_by_role("combobox").click()
            page.get_by_role("option", name="Uncategorized (6 items)", exact=True).click()
            expect(page).to_have_url(re.compile(r"/submit\?report=__uncategorized__$"))
            submit.click()
            dialog = page.get_by_role("dialog", name="Turn VPN on")
            dialog.get_by_role("button", name="VPN is on", exact=True).click()
            expect(page.locator("#terminal-content").get_by_text(
                "Oracle received: Delta Trip, Alpha Cafe", exact=True,
            )).to_have_count(1)
