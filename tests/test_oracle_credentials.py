"""Isolated keychain and sign-in tests: no real credentials or Oracle connections."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from keyring.errors import KeyringLocked
from playwright.sync_api import sync_playwright

import keychain_credentials as credentials
from browser.oracle_login import REJECTED_MESSAGE, SavedOracleLogin
from browser.reliability import OracleOperationCancelled
from browser.scraper import TransactionScraper
from browser.submitter import ReportSubmitter, SubmissionPayload
from web.service import ExpenseService


PORTAL = "https://oracle.example.test/login"
PASSWORD = " synthetic test password "


class ScrapeRecoveryTests(unittest.TestCase):
    def paginated_scraper(self, total, *, on_recovery=None):
        scraper = TransactionScraper(on_recovery=on_recovery)
        scraper.browser_page = Mock()
        scraper.browser_page.is_closed.return_value = False
        scraper.wait_for_step2_credit_card_transactions = Mock()
        scraper.expense_table_go_to_first_page_in_any_frame = Mock()
        scraper.select_transactions_header_checkbox_in_any_frame = Mock(return_value=True)
        scraper.click_text_in_any_frame = Mock(return_value=True)
        scraper._wait_for_oracle_page_stable = Mock()
        scraper._check_oracle_validation = Mock()
        page_number = 1

        def visible_range():
            return page_number, page_number, total

        def advance(**_kwargs):
            nonlocal page_number
            page_number += 1
            return True

        def snapshot():
            return Mock(), {
                "pageRange": visible_range(),
                "rows": [{
                    "row_index": 1, "merchant_name": f"Merchant {page_number}",
                    "transaction_date": "2026-10-12", "currency": "USD", "amount": "9.50",
                }],
            }

        scraper._step2_pick_best_credit_snapshot = Mock(side_effect=snapshot)
        scraper.get_step2_credit_table_page_range_in_any_frame = Mock(side_effect=visible_range)
        scraper.click_expense_table_pagination_next_in_any_frame = Mock(side_effect=advance)
        return scraper

    def test_retry_on_second_page_does_not_rewind_or_duplicate_first_page(self):
        recover = Mock(return_value=True)
        scraper = self.paginated_scraper(2, on_recovery=recover)
        scraper.click_text_in_any_frame.side_effect = [True, False, True]
        scraper._scrape_credit_card_transactions()

        scraper.expense_table_go_to_first_page_in_any_frame.assert_called_once()
        scraper.click_expense_table_pagination_next_in_any_frame.assert_called_once()
        recover.assert_called_once()
        self.assertEqual(recover.call_args.args[0], "Transactions: save page 2")
        self.assertEqual(
            [row["merchant_name"] for row in scraper._scraped_expense_lines],
            ["Merchant 1", "Merchant 2"],
        )

    def test_reaching_the_page_limit_is_an_error_if_oracle_has_more_rows(self):
        scraper = self.paginated_scraper(151)
        with self.assertRaisesRegex(RuntimeError, "more than 150 transaction pages"):
            scraper._scrape_credit_card_transactions()
        self.assertEqual(len(scraper._scraped_expense_lines), 150)


class FakeKeychainTests(unittest.TestCase):
    def setUp(self):
        self.vault = {}
        self.patches = [
            patch.object(credentials, "_oracle_blob", None),
            patch.object(credentials, "_blob", None),
            patch.object(credentials, "_loaded", False),
            patch.object(credentials, "_keychain_gated", False),
            patch("keyring.get_password", side_effect=lambda service, account: self.vault.get(account)),
            patch("keyring.set_password", side_effect=lambda service, account, value: self.vault.update({account: value})),
            patch("keyring.delete_password", side_effect=lambda service, account: self.vault.pop(account, None)),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def save_login(self):
        self.assertIsNone(credentials.save_oracle_credentials(PORTAL, " employee ", PASSWORD))


class CredentialStorageTests(FakeKeychainTests):
    def test_roundtrip_and_restart_preserves_password_whitespace(self):
        self.save_login()
        credentials._oracle_blob = None
        saved = credentials.get_oracle_credentials()
        self.assertEqual(saved["username"], "employee")
        self.assertEqual(saved["password"], PASSWORD)
        self.assertEqual(saved["origin"], "https://oracle.example.test:443")
        saved["password"] = "not the stored password"
        self.assertEqual(credentials.get_oracle_credentials()["password"], PASSWORD)

    def test_openai_update_and_legacy_migration_do_not_remove_oracle(self):
        self.save_login()
        self.vault[credentials.KEYRING_CREDENTIALS_V1] = json.dumps({
            "openai_api_key": "old-api", "expense_portal_password": "legacy",
        })
        self.assertEqual(credentials.get_keychain_openai_key(), "old-api")
        self.assertIsNone(credentials.set_keychain_openai_key("new-api"))
        self.assertEqual(credentials.get_keychain_openai_key(), "new-api")
        self.assertEqual(credentials.get_oracle_credentials()["password"], PASSWORD)
        credentials._loaded = False
        self.assertEqual(credentials.get_keychain_openai_key(), "new-api")

    def test_keep_replace_forget_and_rejection(self):
        self.save_login()
        self.assertIsNone(credentials.save_oracle_credentials(PORTAL, "employee", None))
        old = credentials.get_oracle_credentials()
        self.assertIsNone(credentials.mark_oracle_credentials_rejected(old))
        credentials._oracle_blob = None
        self.assertEqual(credentials.get_oracle_credentials()["rejected"], "true")
        with self.assertRaisesRegex(ValueError, "current password"):
            credentials.save_oracle_credentials(PORTAL, "employee", None)
        self.assertIsNone(credentials.save_oracle_credentials(PORTAL, "employee", "rotated"))
        self.assertEqual(credentials.get_oracle_credentials()["rejected"], "")
        self.assertIsNone(credentials.delete_oracle_credentials())
        credentials._oracle_blob = None
        self.assertEqual(credentials.get_oracle_credentials(), {})

    def test_rejection_does_not_invalidate_concurrently_updated_password(self):
        self.save_login()
        old = credentials.get_oracle_credentials()
        credentials.save_oracle_credentials(PORTAL, "employee", "rotated")
        credentials.mark_oracle_credentials_rejected(old)
        self.assertEqual(credentials.get_oracle_credentials()["rejected"], "")

    def test_new_account_or_origin_requires_password(self):
        self.save_login()
        for url, username in ((PORTAL, "other"), ("https://other.example.test", "employee")):
            with self.subTest(url=url, username=username), self.assertRaises(ValueError):
                credentials.save_oracle_credentials(url, username)
        for url in ("http://oracle.example.test", "https://user:pass@oracle.example.test", ""):
            with self.subTest(url=url), self.assertRaises(ValueError):
                credentials.save_oracle_credentials(url, "employee", PASSWORD)
        self.assertEqual(credentials.oracle_origin("https://[::1]/login"), "https://[::1]:443")

    def test_incomplete_or_corrupt_keychain_entry_is_reported(self):
        for raw in ('not json', '[]', '{"password": "synthetic"}', '{"username": 5}'):
            with self.subTest(raw=raw):
                credentials._oracle_blob = None
                self.vault[credentials.ORACLE_CREDENTIALS] = raw
                with self.assertRaisesRegex(RuntimeError, "Could not read"):
                    credentials.get_oracle_credentials()

    def test_gate_blocks_reads_writes_and_deletion(self):
        self.save_login()
        before = self.vault.copy()
        credentials.enable_keychain_access_gate()
        self.assertEqual(credentials.get_oracle_credentials(), {})
        self.assertIn("Secure storage", credentials.save_oracle_credentials(PORTAL, "employee", PASSWORD))
        self.assertIn("Secure storage", credentials.delete_oracle_credentials())
        self.assertEqual(self.vault, before)

    def test_denied_startup_read_does_not_try_other_entries_or_open_the_gate(self):
        credentials.enable_keychain_access_gate()
        with patch("keyring.get_password", side_effect=KeyringLocked("denied")) as read:
            with self.assertRaisesRegex(RuntimeError, "Could not unlock saved credentials"):
                credentials.grant_keychain_access_after_user_consent(preload_oracle=True)
            self.assertTrue(credentials.is_keychain_access_gated())
            self.assertEqual(credentials.get_keychain_openai_key(), "")
            self.assertEqual(credentials.get_oracle_credentials(), {})
            read.assert_called_once_with(credentials.KEYRING_SERVICE, credentials.KEYRING_CREDENTIALS_V1)

    def test_denied_oracle_read_is_reported_without_retrying_on_workspace_reads(self):
        credentials.enable_keychain_access_gate()
        with patch("keyring.get_password", side_effect=['{"openai_api_key":"synthetic"}', KeyringLocked("denied")]) as read:
            warning = credentials.grant_keychain_access_after_user_consent(preload_oracle=True)
            self.assertIn("Could not read Oracle sign-in", warning)
            self.assertEqual(credentials.get_keychain_openai_key(), "synthetic")
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "Could not read Oracle sign-in"):
                    credentials.get_oracle_credentials()
            self.assertEqual(read.call_count, 2)

    def test_keychain_failures_are_explicit_and_never_update_cache(self):
        self.save_login()
        with patch("keyring.set_password", side_effect=RuntimeError(PASSWORD)):
            error = credentials.save_oracle_credentials(PORTAL, "employee", "new")
            self.assertIn("not saved", error)
            self.assertNotIn(PASSWORD, error)
        self.assertEqual(credentials.get_oracle_credentials()["password"], PASSWORD)
        credentials._oracle_blob = None
        with patch("keyring.get_password", side_effect=RuntimeError(PASSWORD)):
            with self.assertRaisesRegex(RuntimeError, "Could not read") as caught:
                credentials.get_oracle_credentials()
            self.assertNotIn(PASSWORD, str(caught.exception))

    def test_failed_rejection_persistence_still_blocks_this_process(self):
        self.save_login()
        with patch("keyring.set_password", side_effect=RuntimeError("locked")):
            self.assertIsNotNone(credentials.mark_oracle_credentials_rejected(credentials.get_oracle_credentials()))
        self.assertEqual(credentials.get_oracle_credentials()["rejected"], "true")

    def test_service_settings_mask_password_and_do_not_write_login_to_disk(self):
        with tempfile.TemporaryDirectory() as temp:
            service = ExpenseService(Path(temp))
            self.assertEqual(service.save_settings(
                oracle_url=PORTAL, approver="Manager", oracle_username="employee",
                oracle_password=PASSWORD,
            ), [])
            settings = service.get_settings()
            self.assertTrue(settings["oracle_login_saved"])
            self.assertEqual(settings["oracle_username"], "employee")
            self.assertNotIn(PASSWORD, json.dumps(settings))
            raw = service._settings_path().read_text()
            self.assertNotIn(PASSWORD, raw)
            self.assertNotIn("employee", raw)
            self.assertEqual(service.save_settings(oracle_url=PORTAL, oracle_username="employee"), [])
            self.assertEqual(credentials.get_oracle_credentials()["password"], PASSWORD)

    def test_service_reports_save_failure_without_plaintext_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            service = ExpenseService(Path(temp))
            with patch("keyring.set_password", side_effect=RuntimeError("locked")):
                warnings = service.save_settings(
                    oracle_url=PORTAL, oracle_username="employee", oracle_password=PASSWORD,
                )
            self.assertEqual(len(warnings), 1)
            self.assertIn("not saved", warnings[0])
            self.assertNotIn(PASSWORD, service._settings_path().read_text())

    def test_old_provider_settings_do_not_block_oracle_or_delete_saved_keys(self):
        for provider in ("gemini", "claude"):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as temp, patch.dict(
                "os.environ", {}, clear=True,
            ):
                old_key = f"{provider}_api_key"
                self.vault[credentials.KEYRING_CREDENTIALS_V1] = json.dumps({old_key: "legacy-secret"})
                credentials._loaded = False
                service = ExpenseService(Path(temp))
                service._settings_path().write_text(json.dumps({
                    "legacy_url": PORTAL, "approver": "Manager", "receipt_ai_provider": provider,
                }))
                self.assertEqual(service.missing_credentials(), [])
                self.assertTrue(service.credentials_ready())
                self.assertEqual(service.get_receipt_ai_config().api_key, "")
                self.assertEqual(service.analyze_receipts(), {
                    "error": "Add an OpenAI API key in Settings to use OpenAI for receipt AI.",
                })
                self.assertEqual(service.save_settings(openai_key="test-openai"), [])
                self.assertEqual(service.get_receipt_ai_config().api_key, "test-openai")
                self.assertNotIn("receipt_ai_provider", service._load_settings_raw())
                self.assertEqual(json.loads(self.vault[credentials.KEYRING_CREDENTIALS_V1])[old_key], "legacy-secret")

    def test_receipt_ai_prompt_preference_only_applies_to_the_saved_provider(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service = ExpenseService(root)
            preferences = service.get_receipt_ai_preferences()
            self.assertEqual(preferences.default_mode, "openai")
            self.assertTrue(preferences.ask_every_time)
            self.assertEqual(service.get_receipt_ai_config(mode="local").mode, "local")
            self.assertEqual(service.get_receipt_ai_preferences(), preferences)

            self.assertEqual(service.save_settings(receipt_mode="local", receipt_ai_ask_every_time=False), [])
            restarted = ExpenseService(root)
            self.assertEqual(restarted.get_receipt_ai_config().mode, "local")
            self.assertFalse(restarted.get_receipt_ai_preferences().ask_every_time)
            restarted.save_settings(oracle_url=PORTAL, approver="Manager")
            self.assertFalse(restarted.get_receipt_ai_preferences().ask_every_time)

            restarted.save_settings(receipt_mode="openai")
            self.assertTrue(restarted.get_receipt_ai_preferences().ask_every_time)
            restarted.save_settings(receipt_mode="local")
            self.assertTrue(restarted.get_receipt_ai_preferences().ask_every_time)
            restarted.save_settings(receipt_mode="local", receipt_ai_ask_every_time=False)
            restarted.save_settings(receipt_ai_ask_every_time=True)
            self.assertEqual(restarted.get_receipt_ai_preferences().default_mode, "local")
            self.assertTrue(restarted.get_receipt_ai_preferences().ask_every_time)

    def test_clear_openai_key_removes_saved_copies_and_does_not_restore_env_key(self):
        self.save_login()
        self.vault[credentials.KEYRING_CREDENTIALS_V1] = json.dumps({
            "openai_api_key": "test-keychain-key", "gemini_api_key": "other-provider-test-key",
        })
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"OPENAI_API_KEY": "test-env-key"}):
            app_dir = Path(temp)
            settings_path = app_dir / "settings.json"
            settings_path.write_text(json.dumps({
                "openai_api_key": "test-settings-key", "openai_model": "test-model", "receipt_mode": "openai",
            }))
            self.assertIsNone(ExpenseService(app_dir).clear_openai_key())
            self.assertNotIn("OPENAI_API_KEY", os.environ)
            self.assertNotIn("test-settings-key", settings_path.read_text())
            self.assertEqual(credentials.get_oracle_credentials()["password"], PASSWORD)
            saved_keys = json.loads(self.vault[credentials.KEYRING_CREDENTIALS_V1])
            self.assertEqual(saved_keys["openai_api_key"], "")
            self.assertEqual(saved_keys["gemini_api_key"], "other-provider-test-key")

            credentials._loaded = False
            os.environ["OPENAI_API_KEY"] = "test-env-key"
            config = ExpenseService(app_dir).get_receipt_ai_config()
            self.assertEqual(config.api_key, "")
            self.assertEqual(config.model, "test-model")

    def test_clear_openai_key_reports_keychain_failure_and_keeps_key(self):
        credentials.set_keychain_openai_key("existing-test-key")
        with tempfile.TemporaryDirectory() as temp, patch(
            "keyring.set_password", side_effect=RuntimeError("locked"),
        ):
            service = ExpenseService(Path(temp))
            self.assertIn("Could not remove", service.clear_openai_key() or "")
            credentials._loaded = False
            self.assertEqual(service.get_receipt_ai_config().api_key, "existing-test-key")

    def test_reset_removes_ai_keys_and_oracle_sign_in(self):
        self.save_login()
        self.vault[credentials.KEYRING_CREDENTIALS_V1] = json.dumps({
            "openai_api_key": "test-api", "gemini_api_key": "test-gemini", "claude_api_key": "test-claude",
        })
        with tempfile.TemporaryDirectory() as temp:
            ExpenseService(Path(temp)).reset_all_data()
        self.assertEqual(credentials.get_oracle_credentials(), {})
        self.assertEqual(credentials.get_keychain_openai_key(), "")
        self.assertFalse(any(json.loads(self.vault[credentials.KEYRING_CREDENTIALS_V1]).values()))


class SavedLoginBrowserTests(FakeKeychainTests):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        super().setUp()
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.statuses = []
        self.save_login()

    def login_page(self, result="Create Expense Report", url=PORTAL, action=""):
        html = """
        <form action="ACTION"><input name="usernameField">
        <input type="password" name="passwordField">
        <button type="submit">Sign in</button></form>
        <script>
        window.submissions = 0;
        document.querySelector('form').onsubmit = event => {
            event.preventDefault();
            window.submissions++;
            window.loginValues = Array.from(document.querySelectorAll('input')).map(el => el.value);
            document.body.innerHTML = '<p>RESULT</p>';
        };
        </script>
        """.replace("ACTION", action).replace("RESULT", result)
        self.page.route("**/*", lambda route: route.fulfill(body=html, content_type="text/html"))
        self.page.goto(url)
        return SavedOracleLogin(PORTAL, self.statuses.append)

    def test_successful_autofill_submits_once_and_never_logs_password(self):
        login = self.login_page()
        login.poll(self.page)
        login.poll(self.page)
        self.assertEqual(self.page.evaluate("window.submissions"), 1)
        self.assertEqual(self.page.evaluate("window.loginValues"), ["employee", PASSWORD])
        self.assertNotIn(PASSWORD, " ".join(self.statuses))

    def test_rejected_expired_and_locked_login_disable_future_attempts(self):
        for message in (
            "Login failed. Please verify your login information.",
            "Invalid username or password.", "Your password has expired.",
            "Your account is locked.", "You must change your password.",
        ):
            with self.subTest(message=message):
                credentials.save_oracle_credentials(PORTAL, "employee", PASSWORD)
                login = self.login_page(message)
                login.poll(self.page)
                login.poll(self.page)
                self.assertEqual(credentials.get_oracle_credentials()["rejected"], "true")
                credentials._oracle_blob = None
                blocked = SavedOracleLogin(PORTAL, self.statuses.append)
                self.assertTrue(blocked.finished)
                self.assertIn(REJECTED_MESSAGE, self.statuses)
                self.assertEqual(self.page.evaluate("window.submissions"), 1)
                self.page.unroute("**/*")

    def test_mfa_is_manual_without_invalidating_credentials(self):
        login = self.login_page("Enter your verification code")
        login.poll(self.page)
        with patch("browser.oracle_login.time.monotonic", return_value=login.submitted_at + 31):
            login.poll(self.page)
            login.poll(self.page)
        self.assertEqual(self.page.evaluate("window.submissions"), 1)
        self.assertEqual(credentials.get_oracle_credentials()["rejected"], "")
        self.assertEqual(sum("has not reached" in status for status in self.statuses), 1)
        self.page.set_content("<p>Your password has expired.</p>")
        login.poll(self.page)
        self.assertEqual(credentials.get_oracle_credentials()["rejected"], "true")

    def test_redirect_http_or_cross_origin_action_never_receive_password(self):
        for url, action in (
            ("https://sso.example.test/login", ""),
            ("http://oracle.example.test/login", ""),
            (PORTAL, "https://sso.example.test/login"),
        ):
            with self.subTest(url=url, action=action):
                login = self.login_page(url=url, action=action)
                login.poll(self.page)
                self.assertEqual(self.page.locator('input[type="password"]').input_value(), "")
                self.assertEqual(self.page.evaluate("window.submissions"), 0)
                self.page.unroute("**/*")

    def test_missing_credentials_and_changed_portal_do_not_autofill(self):
        credentials.delete_oracle_credentials()
        login = self.login_page()
        login.poll(self.page)
        self.assertEqual(self.page.evaluate("window.submissions"), 0)
        self.save_login()
        other = SavedOracleLogin("https://other.example.test", self.statuses.append)
        self.assertTrue(other.finished)

    def test_manual_login_still_completes_scraper_wait(self):
        login = self.login_page()
        credentials.delete_oracle_credentials()
        self.page.evaluate("setTimeout(() => {document.body.innerHTML = 'Create Expense Report'}, 100)")
        scraper = TransactionScraper(on_status=self.statuses.append)
        scraper.browser_page = self.page
        with patch.object(scraper, "_wait_for_oracle_page_stable"):
            scraper.wait_for_oracle_login(PORTAL, timeout_s=60)
        self.assertTrue(any("session detected" in status for status in self.statuses))

    def test_wait_for_sign_in_honors_cancellation(self):
        self.login_page()
        scraper = TransactionScraper(cancel_check=Mock(side_effect=(False, True)))
        scraper.browser_page = self.page
        with patch("browser.oracle_login.SavedOracleLogin") as login, self.assertRaises(OracleOperationCancelled):
            scraper.wait_for_oracle_login(PORTAL, timeout_s=60)
        login.return_value.poll.assert_called_once_with(self.page)

    def test_approver_picker_requires_matching_display_name(self):
        self.page.set_content("""
            <label for="approver">Approver</label>
            <input id="approver" value="Smith, Jamie Jr"
                   oninput="document.getElementById('match').hidden = this.value !== 'Smith, Jamie'">
            <div role="listbox">
              <div id="match" role="option" hidden
                   onclick="this.dataset.selected = 'true'; document.getElementById('approver').value = this.innerText">
                Smith, Jamie
              </div>
            </div>
        """)
        scraper = TransactionScraper()
        scraper.browser_page = self.page
        self.assertFalse(scraper.fill_approver_in_any_frame("Smith, Jamison"))
        self.assertTrue(scraper.fill_approver_in_any_frame("Smith, Jamie"))
        self.assertEqual(self.page.locator("#match").get_attribute("data-selected"), "true")
        self.assertEqual(self.page.locator("#approver").input_value().strip(), "Smith, Jamie")

    def test_approver_retry_keeps_the_manually_corrected_value(self):
        self.page.set_content('<label for="approver">Approver</label><input id="approver">')
        field = self.page.locator("#approver")

        def correct_in_chromium(_step, _error):
            field.fill("Smith, Jamie")
            return True

        scraper = TransactionScraper(on_recovery=Mock(side_effect=correct_in_chromium))
        scraper.browser_page = self.page
        scraper._set_oracle_approver("Smith, Jamison")
        self.assertEqual(field.input_value(), "Smith, Jamie")
        scraper._on_recovery.assert_called_once()

    def test_scraper_wait_uses_saved_login_and_detects_success(self):
        self.login_page()
        scraper = TransactionScraper(on_status=self.statuses.append)
        scraper.browser_page = self.page
        with patch.object(scraper, "_wait_for_oracle_page_stable"):
            scraper.wait_for_oracle_login(PORTAL, timeout_s=60)
        self.assertEqual(self.page.evaluate("window.submissions"), 1)

    def test_submitter_signs_in_before_report_navigation(self):
        self.login_page()
        submitter = ReportSubmitter(on_status=self.statuses.append)
        submitter.browser_page = self.page
        with (
            patch.object(submitter, "open_browser"),
            patch.object(submitter, "_wait_for_oracle_page_stable"),
            patch.object(submitter, "_oracle_expand_nic_iexpenses_menu", side_effect=RuntimeError("stop after login")),
            patch.object(submitter, "_detach_playwright"),
            self.assertRaisesRegex(RuntimeError, "stop after login"),
        ):
            submitter.submit(PORTAL, SubmissionPayload(report_name="Travel", approver="Manager"))
        self.assertEqual(self.page.evaluate("window.submissions"), 1)
        self.assertTrue(submitter._oracle_shell_ready())

    def test_desktop_uses_the_same_saved_login_without_a_tk_window(self):
        from receipt_automation_ui import ReceiptAutomationUI

        self.login_page()
        callbacks = []
        root = Mock()
        root.after.side_effect = lambda delay, callback: callbacks.append(callback)
        desktop = SimpleNamespace(
            root=root, browser_page=self.page, set_status=self.statuses.append,
            _expense_portal_shell_visible=lambda: "Create Expense Report" in self.page.inner_text("body"),
        )
        ReceiptAutomationUI._start_saved_oracle_login(desktop, PORTAL)
        while callbacks:
            callbacks.pop(0)()
        self.assertEqual(self.page.evaluate("window.submissions"), 1)

    def test_desktop_already_authenticated_wizard_is_not_treated_as_login(self):
        from receipt_automation_ui import ReceiptAutomationUI

        desktop = SimpleNamespace(
            browser_page=self.page, settings=SimpleNamespace(nav_menu_label=""),
            _body_contains_text=lambda marker: False,
            _wizard_any_frame_on_step=lambda step: step == 3,
        )
        self.assertTrue(ReceiptAutomationUI._expense_portal_shell_visible(desktop))

    def test_only_same_origin_iframe_receives_credentials(self):
        for origin, expected_submissions in (
            ("https://oracle.example.test", 1), ("https://sso.example.test", 0),
        ):
            with self.subTest(origin=origin):
                login = self.login_page()
                self.page.set_content(f'<iframe src="{origin}/frame"></iframe>')
                self.page.frame_locator("iframe").locator('input[type="password"]').wait_for()
                login.poll(self.page)
                frame = self.page.frames[1]
                self.assertEqual(frame.evaluate("window.submissions"), expected_submissions)
                if expected_submissions == 0:
                    self.assertEqual(frame.locator('input[type="password"]').input_value(), "")
                self.page.unroute("**/*")


if __name__ == "__main__":
    unittest.main()
