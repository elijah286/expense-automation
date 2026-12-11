"""Settings and scan-confirmation smoke test with isolated data and a fake keychain."""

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
from io import BytesIO
import sys
from pathlib import Path
import keyring
from PIL import Image
vault = {}
keyring.get_password = lambda service, account: vault.get(account)
keyring.set_password = lambda service, account, value: vault.update({account: value})
keyring.delete_password = lambda service, account: vault.pop(account, None)
import web.env_paths
web.env_paths.user_data_dir = lambda: Path(sys.argv[1])
import web.app as module
import keychain_credentials as credentials
from browser.scraper import TransactionScraper
from expense_lines_cache import save_expense_lines_cache
from web.service import ExpenseService
module.svc = ExpenseService(Path(sys.argv[1]))
module.svc.save_settings(oracle_url="https://oracle.example.test/login", approver="Manager")
module._schedule_keychain_consent_if_needed = lambda: None
module._launch_splash = lambda: None
receipt = BytesIO()
Image.new("RGB", (20, 30), "white").save(receipt, format="PNG")
module.svc.import_uploaded_content("synthetic-receipt.png", receipt.getvalue())
save_expense_lines_cache(module.svc.app_dir, [
    {"line_id": "line-1", "merchant_name": "Sample Cafe", "amount": "18.50", "currency": "USD"},
])
ai_calls = []
def analyze(on_status=None, *, ai):
    ai_calls.append(["documents", ai.provider])
    return {"analyzed": 1}
def rescan(line_ids, on_status=None, *, ai):
    ai_calls.append(["transactions", ai.provider, *line_ids])
    return {"llm_updated": 1}
def scrape(**kwargs):
    ai_calls.append(["oracle-import"])
    return {"scraped": 0}
module.svc.analyze_receipts = analyze
module.svc.rescan_lines_for_match = rescan
module.svc.run_scrape = scrape
@module.app.get("/test/ai-calls")
def recorded_ai_calls():
    return ai_calls
@module.app.post("/test/reject")
def reject():
    credentials.mark_oracle_credentials_rejected(credentials.get_oracle_credentials())
    module.activity_log.emit("warning", "[CREDENTIALS_REJECTED] Synthetic rejected sign-in")
    return {"ok": True}
@module.app.get("/test/state")
def state():
    saved = credentials.get_oracle_credentials()
    return {"username": saved.get("username"), "rotated": saved.get("password") == "rotated-test",
            "saved": bool(saved.get("password")), "rejected": saved.get("rejected") == "true"}
@module.ui.page("/test/recovery")
def recovery_page():
    def launch():
        def scrape(on_status, on_recovery):
            scraper = TransactionScraper(
                on_status=on_status, on_recovery=on_recovery,
                get_approver=module.svc._get_oracle_approver,
            )
            scraper.fill_approver_in_any_frame = lambda approver, **kwargs: approver == "Correct, Manager"
            scraper._set_oracle_approver("Stale, Manager")
            on_status("Resumed in the same Oracle operation")
        module._run_background("Test Scrape", scrape, "", oracle=True)
    module.ui.button("Start test scrape", on_click=launch)
    module._build_terminal()
module.ui.run(host="127.0.0.1", port=int(sys.argv[2]), show=False, reload=False)
"""


class OracleSettingsBrowserTests(unittest.TestCase):
    def test_secure_storage_save_replace_reject_recover_and_forget(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            with open(Path(temp) / "server.log", "w+") as log:
                server = subprocess.Popen(
                    [sys.executable, "-c", _SERVER, temp, str(port)], cwd=root,
                    env={**os.environ, "PYTHONPATH": str(root), "OPENAI_API_KEY": "synthetic-api-key"},
                    stdout=log, stderr=log,
                )
                try:
                    base = f"http://127.0.0.1:{port}"
                    for _ in range(100):
                        if server.poll() is not None:
                            log.seek(0)
                            self.fail(log.read())
                        try:
                            with urllib.request.urlopen(base + "/settings", timeout=1) as response:
                                self.assertEqual(response.status, 200)
                            break
                        except (urllib.error.URLError, TimeoutError):
                            time.sleep(0.1)
                    else:
                        log.seek(0)
                        self.fail(f"Isolated settings server did not become ready:\n{log.read()}")
                    with sync_playwright() as pw:
                        browser = pw.chromium.launch(headless=True)
                        page = browser.new_page(viewport={"width": 1280, "height": 1000})
                        page.route("**/*", lambda route: route.continue_()
                                   if route.request.url.startswith(base) else route.abort())
                        errors = []
                        page.on("pageerror", lambda exc: errors.append(str(exc)))
                        page.goto(base + "/settings")
                        ai_card = page.get_by_role("region", name="Receipt AI settings", exact=True)
                        oracle_card = page.get_by_role("region", name="Oracle settings", exact=True)
                        save_ai = ai_card.get_by_role("button", name="Save Receipt AI Settings", exact=True)
                        save_oracle = oracle_card.get_by_role("button", name="Save Oracle Settings", exact=True)
                        page.get_by_role("button", name="Enable secure storage").click()
                        page.get_by_role("dialog").get_by_role("button", name="Continue", exact=True).click()
                        expect(page.get_by_role("button", name="Enable secure storage")).to_have_count(0)
                        page.get_by_label("Oracle username (optional)", exact=True).fill("employee")
                        password = page.get_by_label("Oracle password", exact=True)
                        self.assertEqual(password.get_attribute("type"), "password")
                        password.fill("first-test")
                        save_oracle.click()
                        expect(page.get_by_text("Oracle sign-in saved in the system keychain.", exact=True)).to_be_visible()
                        replacement = page.get_by_label("Replace Oracle password", exact=True)
                        expect(replacement).to_have_value("")
                        expect(page.get_by_label("Oracle username (optional)", exact=True)).to_have_value("employee")
                        save_oracle.click()
                        expect(replacement).to_have_value("")
                        page.request.post(base + "/test/reject")
                        expect(page.get_by_text(
                            "Oracle rejected your saved sign-in. Update your password in Settings, "
                            "or sign in manually in the browser to continue.", exact=True,
                        )).to_be_visible()
                        page.reload()
                        expect(page.get_by_text(
                            "Oracle rejected the saved sign-in. Enter your current password below "
                            "to re-enable automatic login.", exact=True,
                        )).to_be_visible()
                        save_oracle.click()
                        expect(page.get_by_text(
                            "Oracle rejected the saved password. Enter your current password to re-enable sign-in.",
                            exact=True,
                        )).to_be_visible()
                        replacement.fill("rotated-test")
                        save_oracle.click()
                        expect(page.get_by_text("Oracle sign-in saved in the system keychain.", exact=True)).to_be_visible()
                        state = page.request.get(base + "/test/state").json()
                        self.assertTrue(state["rotated"])
                        self.assertFalse(state["rejected"])
                        page.get_by_role("button", name="Forget saved sign-in", exact=True).click()
                        expect(page.get_by_label("Oracle password", exact=True)).to_have_value("")
                        expect(page.get_by_label("Oracle username (optional)", exact=True)).to_have_value("")
                        self.assertFalse(page.request.get(base + "/test/state").json()["saved"])
                        settings = (Path(temp) / "settings.json").read_text()
                        for secret in ("first-test", "rotated-test", "employee"):
                            self.assertNotIn(secret, settings)

                        page.goto(base + "/test/recovery")
                        page.get_by_role("button", name="Start test scrape").click()
                        expect(page.get_by_text("Oracle automation paused", exact=True)).to_be_visible()
                        expect(page.locator("#terminal-wrapper")).not_to_have_class("terminal-wrapper terminal-collapsed")
                        expect(page.locator("#terminal-content")).to_contain_text("Oracle approver 'Manager' could not be verified")

                        page.goto(base + "/settings")
                        approver = page.get_by_label("Approver (display name in Oracle)", exact=True)
                        approver.fill("Correct, Manager")
                        save_oracle.click()
                        expect(page.get_by_text("Oracle settings saved", exact=True)).to_be_visible()
                        page.goto(base + "/test/recovery")
                        page.get_by_role("button", name="Try Again").click()
                        expect(page.locator("#terminal-content")).to_contain_text("Resumed in the same Oracle operation")
                        expect(page.locator("#terminal-content")).to_contain_text("Test Scrape complete")

                        page.goto(base + "/settings")
                        approver.fill("Wrong, Manager")
                        save_oracle.click()
                        expect(page.get_by_text("Oracle settings saved", exact=True)).to_be_visible()
                        page.goto(base + "/test/recovery")
                        page.get_by_role("button", name="Start test scrape").click()
                        page.get_by_role("button", name="Cancel Operation").click()
                        expect(page.locator("#terminal-content")).to_contain_text("Test Scrape cancelled")
                        expect(page.get_by_text("Oracle automation paused", exact=True)).to_have_count(0)
                        self.assertEqual(page.locator("#terminal-content").get_by_text("Test Scrape complete").count(), 1)

                        page.goto(base + "/settings")
                        expect(page.get_by_role("button", name="Save Settings", exact=True)).to_have_count(0)
                        expect(ai_card.get_by_text("You only need one API key.", exact=False)).to_be_visible()
                        expect(ai_card.get_by_text("Currently recommended: OpenAI (gpt-4.1-mini).")).to_be_visible()
                        page.set_viewport_size({"width": 1280, "height": 768})
                        expect(save_ai).to_be_in_viewport(ratio=1)
                        page.set_viewport_size({"width": 1280, "height": 1000})
                        ai_card.get_by_role("button", name="What is sent to AI?", exact=True).click()
                        disclosure = page.get_by_role("dialog", name="Receipt AI data sharing")
                        expect(disclosure.get_by_text("full receipt image or PDF", exact=False)).to_be_visible()
                        expect(disclosure.get_by_text("AI matching sends transaction details", exact=False)).to_be_visible()
                        expect(disclosure.get_by_text("details of confidential purchases", exact=False)).to_be_visible()
                        disclosure.get_by_role("button", name="Close", exact=True).click()
                        expect(disclosure).to_have_count(0)

                        approver.fill("Oracle draft")
                        gemini = ai_card.get_by_label("Gemini API key", exact=True)
                        expect(gemini).to_be_hidden()
                        ai_card.get_by_role("button", name="Gemini", exact=True).click()
                        self.assertEqual(gemini.get_attribute("type"), "password")
                        gemini.fill("synthetic-gemini-key")
                        save_ai.click()
                        expect(page.get_by_text("Receipt AI settings saved", exact=True)).to_be_visible()
                        expect(ai_card.get_by_text("Gemini API key saved (...-key)", exact=True)).to_be_visible()
                        expect(ai_card.get_by_label("Replace Gemini API key", exact=True)).to_have_value("")
                        settings_path = Path(temp) / "settings.json"
                        settings = json.loads(settings_path.read_text())
                        self.assertEqual(settings["receipt_ai_provider"], "gemini")
                        self.assertEqual(settings["approver"], "Wrong, Manager")
                        expect(approver).to_have_value("Oracle draft")

                        ai_card.get_by_role("button", name="OpenAI", exact=True).click()
                        model = ai_card.get_by_label("Model", exact=True)
                        model.fill(" synthetic-openai-model ")
                        save_oracle.click()
                        expect(page.get_by_text("Oracle settings saved", exact=True)).to_be_visible()
                        expect(model).to_have_value(" synthetic-openai-model ")
                        settings = json.loads(settings_path.read_text())
                        self.assertEqual(settings["approver"], "Oracle draft")
                        self.assertEqual(settings["receipt_ai_provider"], "gemini")
                        self.assertNotEqual(settings.get("openai_model"), "synthetic-openai-model")

                        save_ai.click()
                        expect(model).to_have_value("synthetic-openai-model")
                        page.reload()
                        settings = json.loads(settings_path.read_text())
                        self.assertEqual(settings["receipt_ai_provider"], "openai")
                        self.assertEqual(settings["openai_model"], "synthetic-openai-model")
                        self.assertNotIn("synthetic-gemini-key", settings_path.read_text())
                        expect(approver).to_have_value("Oracle draft")
                        ai_card.get_by_role("button", name="Gemini", exact=True).click()
                        expect(ai_card.get_by_text("Gemini API key saved (...-key)", exact=True)).to_be_visible()
                        ai_card.get_by_role("button", name="Claude", exact=True).click()
                        claude = ai_card.get_by_label("Claude API key", exact=True)
                        self.assertEqual(claude.get_attribute("type"), "password")
                        claude.fill("synthetic-claude-key")
                        save_ai.click()
                        expect(ai_card.get_by_text("Current provider: Claude", exact=True)).to_be_visible()
                        page.reload()
                        expect(ai_card.get_by_label("Replace Claude API key", exact=True)).to_have_value("")
                        expect(ai_card.get_by_text("Claude API key saved (...-key)", exact=True)).to_be_visible()
                        self.assertEqual(json.loads(settings_path.read_text())["receipt_ai_provider"], "claude")
                        self.assertNotIn("synthetic-claude-key", settings_path.read_text())

                        page.get_by_role("button", name="Expense Automator", exact=True).click()
                        about = page.get_by_role("dialog", name="About Expense Automator")
                        expect(about).to_be_visible()
                        expect(about.get_by_text("provider selected in Settings", exact=False)).to_be_visible()
                        expect(about.get_by_text("Google Gemini", exact=False)).to_be_visible()
                        expect(about.get_by_text("Anthropic Claude", exact=False)).to_be_visible()
                        expect(about.get_by_role("button", name="Check for Updates")).to_be_visible()

                        page.goto(base + "/documents")
                        scan = page.get_by_role("button", name="Scan Unreviewed (1)", exact=True)
                        scan.click()
                        expect(disclosure.get_by_text("scan unreviewed receipts using Claude", exact=False)).to_be_visible()
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), [])
                        disclosure.get_by_role("button", name="Cancel", exact=True).click()
                        expect(disclosure).to_have_count(0)
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), [])
                        scan.click()
                        disclosure.get_by_role("button", name="Continue with Claude", exact=True).click()
                        expect(page.locator("#terminal-content")).to_contain_text("Receipt Analysis complete")
                        calls = [["documents", "claude"]]
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)

                        page.goto(base + "/matching?line=line-1")
                        rescan = page.locator(".detail-side-drawer").get_by_role("button", name="Rescan", exact=True)
                        rescan.click()
                        expect(disclosure.get_by_text("match this transaction using Claude", exact=False)).to_be_visible()
                        expect(disclosure.get_by_text("details of confidential purchases", exact=False)).to_be_visible()
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)
                        disclosure.get_by_role("button", name="Continue with Claude", exact=True).click()
                        expect(page.locator("#terminal-content")).to_contain_text("Matching complete")
                        calls.append(["transactions", "claude", "line-1"])
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)

                        page.goto(base + "/transactions")
                        page.get_by_role("button", name="Scrape Transactions", exact=True).click()
                        oracle_notice = page.get_by_role("dialog", name="Turn VPN on")
                        expect(oracle_notice.get_by_text("This import does not send data to AI.", exact=False)).to_be_visible()
                        oracle_notice.get_by_role("button", name="Cancel", exact=True).click()
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)
                        self.assertEqual(errors, [])
                        browser.close()
                finally:
                    server.terminate()
                    try:
                        server.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait(timeout=10)
                log.seek(0)
                output = log.read()
                self.assertNotIn("Traceback", output, output)
                self.assertNotIn("rotated-test", output)
                self.assertNotIn("synthetic-claude-key", output)


if __name__ == "__main__":
    unittest.main()
