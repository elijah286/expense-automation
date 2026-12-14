"""Settings and scan-confirmation smoke test with isolated data and a fake keychain."""

import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from playwright.sync_api import Page, expect, sync_playwright


_SERVER = """
from io import BytesIO
import json
import threading
import time
import sys
from pathlib import Path
import keyring
from PIL import Image
import keychain_credentials as credentials
vault = {credentials.KEYRING_CREDENTIALS_V1: json.dumps({"openai_api_key": "existing-test-key-1234"})}
keyring.get_password = lambda service, account: vault.get(account)
keyring.set_password = lambda service, account, value: vault.update({account: value})
keyring.delete_password = lambda service, account: vault.pop(account, None)
import web.env_paths
web.env_paths.user_data_dir = lambda: Path(sys.argv[1])
import web.app as module
import local_qwen
from browser.scraper import TransactionScraper
from expense_lines_cache import save_expense_lines_cache
from web.service import ExpenseService
module.svc = ExpenseService(Path(sys.argv[1]))
module.svc.save_settings(oracle_url="https://oracle.example.test/login", approver="Manager")
module._schedule_keychain_consent_if_needed = lambda: None
module._launch_splash = lambda: None
module._ensure_update_check = lambda: None
def install_local_qwen(app_dir, *, on_status, cancel_check):
    failure = app_dir / "test-qwen-setup-failure"
    if failure.is_file():
        message = failure.read_text()
        failure.unlink()
        raise RuntimeError(message)
    on_status("Running a test scan on this computer...")
    (app_dir / "test-qwen-installed").touch()
    return 0.1
local_qwen.install_local_qwen = install_local_qwen
local_qwen.local_qwen_installed = lambda app_dir: (app_dir / "test-qwen-installed").is_file()
local_qwen.local_qwen_supported = lambda: True
receipt = BytesIO()
Image.new("RGB", (20, 30), "white").save(receipt, format="PNG")
module.svc.import_uploaded_content("synthetic-receipt.png", receipt.getvalue())
save_expense_lines_cache(module.svc.app_dir, [
    {"line_id": "line-1", "merchant_name": "Sample Cafe", "amount": "18.50", "currency": "USD"},
])
ai_calls = []
model_release = threading.Event()
model_release.set()
model_cancelled = threading.Event()

def analyze(on_status=None, *, ai, on_receipt_status=None):
    ai_calls.append(["documents", ai.label, ai.model])
    if ai.mode == "local":
        on_status("Scanning a test receipt with Qwen")
        deadline = time.monotonic() + 10
        while not model_release.wait(0.05) and time.monotonic() < deadline:
            if module.activity_log.is_cancel_requested():
                ai_calls.append(["qwen-cancelled"])
                model_cancelled.set()
                model_release.wait(5)
                return {"analyzed": 0}
    else:
        on_status("Scanning a test receipt with OpenAI")
        if not model_release.wait(30):
            raise TimeoutError("Test did not release the OpenAI scan")
    return {"analyzed": 1}
def rescan(line_ids, on_status=None, *, ai):
    ai_calls.append(["transactions", ai.label, ai.model, *line_ids])
    return {"llm_updated": 1}
def auto_match(on_status=None, *, ai, report_id, line_ids):
    ai_calls.append(["auto-match", ai.label, ai.model, *line_ids])
    on_status("Synthetic Auto-Match checked a receipt with Qwen")
    if not model_release.wait(10):
        raise TimeoutError("Test did not release Auto-Match")
    return {"llm_updated": 1}
def scrape(**kwargs):
    ai_calls.append(["oracle-import"])
    return {"scraped": 1, "before": 1, "after": 1, "new": 0, "removed": 0, "ambiguous": 0}
module.svc.analyze_receipts = analyze
module.svc.rescan_lines_for_match = rescan
module.svc.run_full_matching_pipeline = auto_match
module.svc.run_scrape = scrape
@module.app.get("/test/ai-calls")
def recorded_ai_calls():
    return ai_calls
@module.app.post("/test/model-hold")
def hold_model():
    model_release.clear()
@module.app.post("/test/model-release")
def release_model():
    model_release.set()
@module.app.get("/test/model-cancelled")
def wait_for_model_cancelled():
    return model_cancelled.wait(3)
@module.app.post("/test/reject")
def reject():
    credentials.mark_oracle_credentials_rejected(credentials.get_oracle_credentials())
    module.activity_log.emit("warning", "[CREDENTIALS_REJECTED] Synthetic rejected sign-in")
    return {"ok": True}
@module.app.get("/test/state")
def state():
    saved = credentials.get_oracle_credentials()
    return {"username": saved.get("username"), "rotated": saved.get("password") == "rotated-test",
            "saved": bool(saved.get("password")), "rejected": saved.get("rejected") == "true",
            "openai_key_hint": module.svc.get_settings()["openai_key_hint"]}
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
    def _check_about_dialog(self, page: Page) -> None:
        # Let NiceGUI sync the desktop drawer after reload before crossing its mobile breakpoint.
        page.wait_for_function("window.did_handshake === true")
        expect(page.locator("#terminal-toggle")).to_be_enabled()
        page.set_viewport_size({"width": 390, "height": 640})
        page.get_by_role("button", name="Expense Automator", exact=True).click()
        about = page.get_by_role("dialog", name="About Expense Automator")
        expect(about.get_by_role("link", name="Download Expense Automator", exact=True)).to_have_attribute(
            "href", "https://expense-automation-production-d3f7.up.railway.app/"
        )
        expect(about.get_by_text("OpenAI receives full receipt images or PDFs", exact=False)).to_be_visible()
        expect(about.get_by_text("without warranty", exact=False)).to_be_visible()
        expect(about.get_by_role("link", name="Visit the Expense Automator website")).to_be_visible()

        about.get_by_text("How much does it cost to scan?", exact=True).click()
        expect(about.get_by_text("$0.002 USD", exact=False)).to_be_visible()
        expect(about.get_by_text("without warranty", exact=False)).to_be_hidden()

        about.get_by_text("Have an idea or suggestion?", exact=True).click()
        repo = "https://github.com/elijah286/expense-automation"
        expect(about.get_by_role("link", name="Join the discussion")).to_have_attribute("href", f"{repo}/discussions")
        expect(about.get_by_role("link", name="Report a bug")).to_have_attribute("href", f"{repo}/issues/new/choose")
        expect(about.get_by_role("link", name="Read the docs")).to_have_attribute("href", f"{repo}#readme")

        about.get_by_text("Want to contribute code?", exact=True).click()
        prompt = about.get_by_role("textbox", name="IDE setup prompt")
        expect(prompt).not_to_be_editable()
        prompt_text = prompt.input_value()
        self.assertIn("Clone my fork", prompt_text)
        self.assertIn("open a pull request against elijah286/expense-automation:main", prompt_text)
        page.evaluate("""Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            value: {writeText: async text => { window.copiedIdePrompt = text; }},
        })""")
        copy_prompt = about.get_by_role("button", name="Copy IDE prompt")
        copy_prompt.click()
        expect(page.get_by_text("IDE prompt copied.", exact=True)).to_be_visible()
        self.assertEqual(page.evaluate("window.copiedIdePrompt"), prompt_text)

        page.evaluate("""() => {
            navigator.clipboard.writeText = () => Promise.reject(new Error('Denied'));
        }""")
        copy_prompt.click()
        expect(page.get_by_text("Clipboard unavailable.", exact=False)).to_be_visible()
        expect(prompt).to_have_value(prompt_text)
        expect(about.get_by_role("button", name="Check for Updates")).to_be_in_viewport(ratio=1)
        about.get_by_role("button", name="Close", exact=True).click()
        expect(about).to_have_count(0)
        page.set_viewport_size({"width": 1280, "height": 1000})

    def test_secure_storage_save_replace_reject_recover_and_forget(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            with open(Path(temp) / "server.log", "w+") as log:
                server = subprocess.Popen(
                    [sys.executable, "-c", _SERVER, temp, str(port)], cwd=root,
                    env={
                        **os.environ, "PYTHONPATH": str(root), "OPENAI_API_KEY": "synthetic-api-key",
                        "EXPENSE_AUTOMATOR_IMPACT_URL": "https://impact.example.test/api/impact/v1",
                    },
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
                        usage_card = page.get_by_role("region", name="Usage reporting settings", exact=True)
                        share_usage = usage_card.get_by_role("checkbox", name="Share anonymous usage", exact=True)
                        portal = page.get_by_label("Portal URL", exact=True)
                        expect(share_usage).not_to_be_checked()
                        portal.fill("https://unsaved.example.test/login")
                        share_usage.click()
                        usage_card.get_by_role("button", name="Save Usage Reporting Settings").click()
                        expect(page.get_by_text("Usage reporting settings saved", exact=True)).to_be_visible()
                        expect(portal).to_have_value("https://unsaved.example.test/login")
                        page.reload()
                        expect(share_usage).to_be_checked()
                        expect(portal).to_have_value("https://oracle.example.test/login")

                        ai_card = page.get_by_role("region", name="Receipt AI settings", exact=True)
                        oracle_card = page.get_by_role("region", name="Oracle settings", exact=True)
                        banner = page.get_by_role("region", name="Background activity")
                        picker = page.get_by_role("dialog", name="Choose a receipt AI provider")
                        openai = picker.get_by_role("button", name="OpenAI", exact=True)
                        qwen = picker.get_by_role("button", name="Local Qwen", exact=True)
                        remember = picker.get_by_role("checkbox", name="Do not ask again")
                        ask_every_time = ai_card.get_by_role("switch", name="Ask me every time")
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
                        dialog = page.get_by_role("dialog", name="Oracle automation paused")
                        expect(dialog.get_by_text("Oracle automation paused", exact=True)).to_be_visible()
                        expect(dialog).to_contain_text("Oracle approver 'Manager' could not be verified")
                        expect(dialog).to_contain_text("Save the exact display name in Settings")
                        expect(page.locator("#terminal-wrapper")).not_to_have_class("terminal-wrapper terminal-collapsed")
                        expect(page.locator("#terminal-content")).to_contain_text("Oracle approver 'Manager' could not be verified")

                        page.goto(base + "/settings")
                        expect(banner.get_by_role("status")).to_contain_text("Paused:")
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
                        expect(page.get_by_text("Classification", exact=True)).to_have_count(0)
                        expect(ai_card.get_by_label("Model", exact=True)).to_have_value("gpt-4.1-mini")
                        expect(ask_every_time).to_be_checked()
                        expect(ai_card.get_by_role(
                            "checkbox", name="Generate rich descriptions", exact=True,
                        )).to_have_count(0)
                        expect(ai_card).not_to_contain_text("Gemini")
                        expect(ai_card).not_to_contain_text("Claude")
                        page.set_viewport_size({"width": 1280, "height": 768})
                        save_ai.scroll_into_view_if_needed()
                        expect(save_ai).to_be_in_viewport(ratio=1)
                        page.set_viewport_size({"width": 1280, "height": 1000})
                        ai_card.get_by_role("button", name="What is sent to AI?", exact=True).click()
                        disclosure = page.get_by_role("dialog", name="Receipt AI data sharing")
                        expect(disclosure.get_by_text("full receipt image or PDF", exact=False)).to_be_visible()
                        expect(disclosure.get_by_text("AI matching sends transaction details", exact=False)).to_be_visible()
                        expect(disclosure.get_by_text("a category and a short description", exact=False)).to_be_visible()
                        expect(disclosure.get_by_text("details of confidential purchases", exact=False)).to_be_visible()
                        disclosure.get_by_role("button", name="Close", exact=True).click()
                        expect(disclosure).to_have_count(0)

                        approver.fill("Oracle draft")
                        model = ai_card.get_by_label("Model", exact=True)
                        model.fill("Unsaved model")
                        key = ai_card.get_by_label("Replace OpenAI API key", exact=True)
                        saved_key = ai_card.get_by_text("OpenAI API key saved (...1234)", exact=True)
                        expect(saved_key).to_be_visible()
                        expect(key).not_to_be_editable()
                        key.click()
                        replace_key = page.get_by_role("dialog", name="Replace OpenAI API key", exact=True)
                        expect(replace_key.get_by_text("It cannot be recovered", exact=False)).to_be_visible()
                        replace_key.get_by_role("button", name="Cancel", exact=True).click()
                        expect(replace_key).to_have_count(0)
                        expect(saved_key).to_be_visible()
                        expect(key).not_to_be_editable()
                        self.assertEqual(page.request.get(base + "/test/state").json()["openai_key_hint"], "...1234")

                        key.press("Enter")
                        replace_key.get_by_role("button", name="Clear saved key", exact=True).click()
                        expect(replace_key).to_have_count(0)
                        expect(saved_key).to_have_count(0)
                        self.assertEqual(page.request.get(base + "/test/state").json()["openai_key_hint"], "")
                        new_key = ai_card.get_by_label("OpenAI API key", exact=True)
                        expect(new_key).to_have_attribute("type", "password")
                        expect(new_key).to_be_editable()
                        expect(model).to_have_value("Unsaved model")
                        expect(approver).to_have_value("Oracle draft")

                        without_ai = browser.new_page(viewport={"width": 390, "height": 780})
                        without_ai.route("**/*", lambda route: route.continue_()
                                         if route.request.url.startswith(base) else route.abort())
                        without_ai.goto(base + "/")
                        expect(without_ai.get_by_role("region", name="Workspace snapshot")).to_be_visible()
                        without_ai.goto(base + "/documents")
                        without_ai.get_by_role("button", name="Scan Unreviewed (1)", exact=True).click()
                        not_ready = without_ai.get_by_role("dialog", name="Choose a receipt AI provider")
                        expect(not_ready.get_by_role("button", name="OpenAI", exact=True)).to_have_attribute(
                            "aria-pressed", "true",
                        )
                        expect(not_ready.get_by_role("button", name="Continue with OpenAI")).to_be_disabled()
                        not_ready.get_by_role("button", name="Local Qwen", exact=True).click()
                        expect(not_ready.get_by_role("button", name="Continue with Qwen")).to_be_disabled()
                        not_ready.get_by_role("button", name="Set up Local Qwen in Settings").click()
                        expect(without_ai).to_have_url(base + "/settings#receipt-ai-local")
                        local_setup = without_ai.get_by_role("group", name="Local Qwen setup")
                        expect(local_setup).to_be_in_viewport()
                        local_setup.get_by_role("button", name="Install local Qwen", exact=False).click()
                        without_ai.get_by_role("dialog", name="Local model: performance and battery").get_by_role(
                            "button", name="Cancel", exact=True,
                        ).click()
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), [])
                        without_ai.close()

                        new_key.fill("synthetic-openai-key")
                        save_ai.click()
                        expect(page.get_by_text("Receipt AI settings saved", exact=True)).to_be_visible()
                        expect(ai_card.get_by_text("OpenAI API key saved (...-key)", exact=True)).to_be_visible()
                        expect(key).to_have_value("")
                        settings_path = Path(temp) / "settings.json"
                        settings = json.loads(settings_path.read_text())
                        self.assertEqual(settings["approver"], "Wrong, Manager")
                        self.assertNotIn("generate_rich_descriptions", settings)
                        expect(approver).to_have_value("Oracle draft")

                        model.fill(" synthetic-openai-model ")
                        save_oracle.click()
                        expect(page.get_by_text("Oracle settings saved", exact=True)).to_be_visible()
                        expect(model).to_have_value(" synthetic-openai-model ")
                        settings = json.loads(settings_path.read_text())
                        self.assertEqual(settings["approver"], "Oracle draft")
                        self.assertNotEqual(settings.get("openai_model"), "synthetic-openai-model")

                        save_ai.click()
                        expect(model).to_have_value("synthetic-openai-model")
                        page.reload()
                        settings = json.loads(settings_path.read_text())
                        self.assertEqual(settings["openai_model"], "synthetic-openai-model")
                        self.assertNotIn("synthetic-openai-key", settings_path.read_text())
                        expect(approver).to_have_value("Oracle draft")

                        self._check_about_dialog(page)

                        page.goto(base + "/documents")
                        scan = page.get_by_role("button", name="Scan Unreviewed (1)", exact=True)
                        scan.click()
                        expect(picker.get_by_text("scan unreviewed receipts using OpenAI", exact=False)).to_be_visible()
                        expect(picker.get_by_text("full receipt image or PDF", exact=False)).to_be_visible()
                        expect(picker.get_by_text("AI matching sends transaction details", exact=False)).to_have_count(0)
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), [])
                        picker.get_by_role("button", name="Cancel", exact=True).click()
                        expect(picker).to_have_count(0)
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), [])
                        scan.click()
                        self.assertTrue(page.request.post(base + "/test/model-hold").ok)
                        picker.get_by_role("button", name="Continue with OpenAI", exact=True).click()
                        expect(banner.get_by_role("status")).to_contain_text("Scanning a test receipt with OpenAI")
                        calls = [["documents", "OpenAI", "synthetic-openai-model"]]
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)

                        page.goto(base + "/matching?line=line-1")
                        rescan = page.locator(".detail-side-drawer").get_by_role("button", name="Rescan", exact=True)
                        rescan.click()
                        expect(page.get_by_text("Unscanned documents", exact=True)).to_be_visible()
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)
                        page.get_by_role("button", name="Match scanned only", exact=True).click()
                        expect(picker.get_by_text("match this transaction using OpenAI", exact=False)).to_be_visible()
                        expect(picker.get_by_text("details of confidential purchases", exact=False)).to_be_visible()
                        expect(picker.get_by_text("full receipt image or PDF", exact=False)).to_have_count(0)
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)
                        picker.get_by_role("button", name="Continue with OpenAI", exact=True).click()
                        expect(page.locator("#terminal-content")).to_contain_text("Matching complete")
                        calls.append(["transactions", "OpenAI", "synthetic-openai-model", "line-1"])
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)
                        expect(banner.get_by_role("status")).to_contain_text("Scanning a test receipt with OpenAI")
                        self.assertTrue(page.request.post(base + "/test/model-release").ok)
                        expect(page.locator("#terminal-content")).to_contain_text("Receipt Analysis complete")
                        expect(banner).to_be_hidden()

                        page.goto(base + "/transactions")
                        page.get_by_role("button", name="Scrape Transactions", exact=True).click()
                        oracle_notice = page.get_by_role("dialog", name="Turn VPN on")
                        expect(oracle_notice.get_by_text("This import does not send data to AI.", exact=False)).to_be_visible()
                        oracle_notice.get_by_role("button", name="Cancel", exact=True).click()
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)

                        page.goto(base + "/settings")
                        expect(ai_card.get_by_role("group", name="Local Qwen setup")).to_be_visible()
                        expect(ai_card.get_by_role("group", name="OpenAI setup")).to_be_visible()
                        expect(ai_card.get_by_role("button", name="OpenAI", exact=True)).to_have_attribute(
                            "aria-pressed", "true",
                        )
                        expect(ai_card.get_by_text("Verify extracted fields and matches", exact=False)).to_be_visible()
                        expect(key).to_be_visible()
                        model_warning = page.get_by_role("dialog", name="Local model: performance and battery")
                        install = ai_card.get_by_role("button", name="Install local Qwen", exact=False)
                        install.click()
                        expect(model_warning.get_by_text("battery may drain faster", exact=False)).to_be_visible()
                        expect(model_warning.get_by_text("Setup may download", exact=False)).to_be_visible()
                        model_warning.get_by_role("button", name="Cancel", exact=True).click()
                        expect(model_warning).to_have_count(0)
                        expect(ai_card.get_by_text("Local Qwen not installed.", exact=True)).to_be_visible()
                        verify_setup = runpy.run_path(str(root / "packaging" / "check_qwen_windows.py"))["_verify_qwen_setup"]
                        setup_failure = Path(temp) / "test-qwen-setup-failure"
                        setup_failure.write_text("The bundled Qwen runtime is damaged.")
                        with self.assertRaisesRegex(RuntimeError, "The bundled Qwen runtime is damaged"):
                            verify_setup(page)
                        expect(banner).to_be_hidden()
                        expect(ai_card.get_by_text("Local Qwen not installed.", exact=True)).to_be_visible()
                        setup_failure.write_text("Could not download Qwen. Check your connection and try again.")
                        verify_setup(page)
                        expect(ai_card.get_by_text("Local Qwen installed. Test scan:", exact=False)).to_be_visible()
                        expect(ai_card.get_by_role("button", name="Repair local Qwen")).to_be_visible()
                        self.assertEqual(json.loads(settings_path.read_text())["receipt_mode"], "openai")

                        page.goto(base + "/documents")
                        scan.click()
                        qwen.click()
                        expect(picker.get_by_text("scan unreviewed receipts with Qwen", exact=False)).to_be_visible()
                        expect(picker.get_by_text("Receipt AI stays on this computer.")).to_be_visible()
                        expect(picker.get_by_text("16 GB RAM recommended", exact=False)).to_be_visible()
                        expect(picker.get_by_text("Data is sent to OpenAI.")).to_have_count(0)
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)
                        remember.click()
                        expect(remember).to_be_checked()
                        openai.click()
                        expect(picker.get_by_role("button", name="Continue with OpenAI")).to_be_enabled()
                        expect(remember).not_to_be_checked()
                        qwen.click()
                        expect(picker.get_by_role("button", name="Continue with Qwen")).to_be_enabled()
                        remember.click()
                        expect(remember).to_be_checked()
                        picker.get_by_role("button", name="Cancel", exact=True).click()
                        expect(picker).to_have_count(0)
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)
                        scan.click()
                        expect(openai).to_have_attribute("aria-pressed", "true")
                        qwen.click()
                        page.request.post(base + "/test/model-hold")
                        picker.get_by_role("button", name="Continue with Qwen", exact=True).click()
                        expect(picker).to_have_count(0)
                        progress = banner.get_by_role("progressbar")
                        expect(banner.get_by_role("status")).to_contain_text("Scanning a test receipt with Qwen")
                        expect(progress).to_be_visible()
                        self.assertTrue(progress.evaluate("(bar) => bar.matches(':indeterminate')"))

                        page.goto(base + "/settings")
                        expect(banner).to_be_visible()
                        page.get_by_role("button", name="Reset to Defaults").click()
                        page.get_by_role("button", name="Reset Everything").click()
                        expect(page.get_by_text("Finish or cancel Qwen before resetting the app.")).to_be_visible()

                        cancel_qwen = banner.get_by_role("button", name="Cancel", exact=True)
                        cancel_qwen.click()
                        expect(banner.get_by_role("status")).to_contain_text("Stopping Qwen")
                        expect(cancel_qwen).to_be_disabled()
                        self.assertTrue(page.request.get(base + "/test/model-cancelled").json())
                        expect(banner).to_be_visible()
                        page.request.post(base + "/test/model-release")
                        expect(banner).to_be_hidden()
                        expect(page.locator("#terminal-content")).to_contain_text("Receipt Analysis stopped by user")
                        calls.append(["documents", "this device", "Qwen3-VL-2B-Instruct"])
                        calls.append(["qwen-cancelled"])
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)

                        page.goto(base + "/matching?line=line-1")
                        rescan.click()
                        page.get_by_role("button", name="Match scanned only", exact=True).click()
                        expect(openai).to_have_attribute("aria-pressed", "true")
                        qwen.click()
                        expect(picker.get_by_text("match this transaction with Qwen", exact=False)).to_be_visible()
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)
                        remember.click()
                        expect(remember).to_be_checked()
                        picker.get_by_role("button", name="Continue with Qwen", exact=True).click()
                        expect(picker).to_have_count(0)
                        calls.append(["transactions", "this device", "Qwen3-VL-2B-Instruct", "line-1"])
                        page.wait_for_function(
                            "async count => (await (await fetch('/test/ai-calls')).json()).length === count", arg=len(calls),
                        )
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)

                        page.reload()
                        expect(page.get_by_text("Using Local Qwen. Stays on this device.").first).to_be_visible()
                        rescan.click()
                        page.get_by_role("button", name="Match scanned only", exact=True).click()
                        calls.append(["transactions", "this device", "Qwen3-VL-2B-Instruct", "line-1"])
                        page.wait_for_function(
                            "async count => (await (await fetch('/test/ai-calls')).json()).length === count", arg=len(calls),
                        )
                        expect(picker).to_have_count(0)
                        page.get_by_role("button", name="Change receipt AI provider for this transaction").click()
                        page.get_by_role("button", name="Match scanned only", exact=True).click()
                        openai.click()
                        expect(picker.get_by_text("Data is sent to OpenAI.")).to_be_visible()
                        picker.get_by_role("button", name="Continue with OpenAI", exact=True).click()
                        calls.append(["transactions", "OpenAI", "synthetic-openai-model", "line-1"])
                        page.wait_for_function(
                            "async count => (await (await fetch('/test/ai-calls')).json()).length === count", arg=len(calls),
                        )
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)

                        page.goto(base + "/documents")
                        page.locator(".receipt-card .receipt-thumbnail").click(button="right")
                        expect(page.get_by_text("Rescan receipt", exact=True)).to_be_visible()
                        page.get_by_role("button", name="Change receipt AI provider for this receipt").click()
                        expect(picker.get_by_text("rescan this receipt with Qwen", exact=False)).to_be_visible()
                        picker.get_by_role("button", name="Cancel", exact=True).click()
                        expect(picker).to_have_count(0)
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)

                        page.goto(base + "/matching")
                        page.get_by_role("button", name="Change receipt AI provider for Auto-Match").click()
                        page.get_by_role("button", name="Scan first, then match", exact=True).click()
                        expect(qwen).to_have_attribute("aria-pressed", "true")
                        openai.click()
                        expect(picker.get_by_text("full receipt image or PDF", exact=False)).to_be_visible()
                        expect(picker.get_by_text("AI matching sends transaction details", exact=False)).to_be_visible()
                        qwen.click()
                        expect(picker.get_by_text("scan and match receipts with Qwen", exact=False)).to_be_visible()
                        expect(banner).to_be_hidden()
                        self.assertTrue(page.request.post(base + "/test/model-hold").ok)
                        picker.get_by_role("button", name="Continue with Qwen", exact=True).click()
                        expect(banner.get_by_role("status")).to_contain_text("Scanning a test receipt with Qwen")
                        self.assertTrue(page.request.post(base + "/test/model-release").ok)
                        expect(banner).to_be_hidden()
                        calls.extend([
                            ["documents", "this device", "Qwen3-VL-2B-Instruct"],
                            ["auto-match", "this device", "Qwen3-VL-2B-Instruct", "line-1"],
                        ])
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)

                        install_marker = Path(temp) / "test-qwen-installed"
                        install_marker.unlink()
                        page.goto(base + "/documents")
                        scan.click()
                        expect(qwen).to_have_attribute("aria-pressed", "true")
                        expect(picker.get_by_role("button", name="Continue with Qwen")).to_be_disabled()
                        self.assertEqual(page.request.get(base + "/test/ai-calls").json(), calls)
                        picker.get_by_role("button", name="Cancel", exact=True).click()
                        expect(picker).to_have_count(0)
                        install_marker.touch()

                        page.goto(base + "/settings")
                        expect(ask_every_time).not_to_be_checked()
                        ask_every_time.click()
                        expect(ask_every_time).to_be_checked()
                        save_ai.click()
                        expect(page.get_by_text("Receipt AI settings saved", exact=True)).to_be_visible()
                        page.goto(base + "/documents")
                        scan.click()
                        expect(qwen).to_have_attribute("aria-pressed", "true")
                        picker.get_by_role("button", name="Cancel", exact=True).click()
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
                self.assertNotIn("synthetic-openai-key", output)


if __name__ == "__main__":
    unittest.main()
