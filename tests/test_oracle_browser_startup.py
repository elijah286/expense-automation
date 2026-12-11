"""Exercise the Chromium startup path without connecting to Oracle."""

import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from browser import scraper
from browser.runtime import BrowserWindow, BrowserWindowBounds


class OracleBrowserStartupTests(unittest.TestCase):
    def setUp(self):
        self.portal_requests = 0
        self.unavailable = threading.Event()
        self.skip_first_navigation = False
        self.screen_info: str | None = None
        test = self

        class Portal(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/oracle":
                    test.portal_requests += 1
                    if test.unavailable.is_set() or (
                        test.skip_first_navigation and test.portal_requests == 1
                    ):
                        self.send_response(204)
                    else:
                        self.send_response(302)
                        self.send_header("Location", "/sso")
                    self.end_headers()
                elif self.path == "/sso":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<title>Oracle test sign-in</title>")
                else:
                    self.send_error(404)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Portal)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        self.portal_url = f"http://127.0.0.1:{server.server_port}/oracle"

        temp = tempfile.TemporaryDirectory(prefix="oracle-browser-test-")
        self.addCleanup(temp.cleanup)
        profile = Path(temp.name)
        popen = subprocess.Popen

        def launch_headless(args, *extra, **kwargs):
            if isinstance(args, (list, tuple)) and f"--user-data-dir={profile}" in args:
                screen_args = [f"--screen-info={self.screen_info}"] if self.screen_info else []
                args = [args[0], "--headless=new", "--disable-background-networking", *screen_args, *args[1:]]
            return popen(args, *extra, **kwargs)

        for item in (
            patch.object(scraper, "CHROMIUM_USER_DATA", profile),
            patch.object(scraper.subprocess, "Popen", side_effect=launch_headless),
            patch.object(scraper.TransactionScraper, "_CHROMIUM_ATTACH_TIMEOUT_MS", 3500),
            patch.object(scraper.TransactionScraper, "_activate_macos_chromium"),
        ):
            item.start()
            self.addCleanup(item.stop)

    def start_browser(self, **kwargs):
        browser = scraper.TransactionScraper(**kwargs)
        self.addCleanup(browser.close_browser)
        browser._open_oracle_browser(self.portal_url)
        assert browser.browser_page is not None
        self.assertEqual(browser.browser_page.title(), "Oracle test sign-in")
        return browser

    def test_recovers_when_initial_navigation_never_commits(self):
        self.skip_first_navigation = True
        self.start_browser()
        self.assertEqual(self.portal_requests, 2)

    def test_does_not_reload_a_successful_sso_redirect(self):
        self.start_browser()
        self.assertEqual(self.portal_requests, 1)

    def test_positions_startup_window_and_restores_it_for_sign_in(self):
        self.screen_info = "{0,0 1280x900}{-1600,-100 1600x1000}"
        placement = BrowserWindowBounds(-908, 0, 896, 800)
        window = BrowserWindow(placement)
        browser = self.start_browser(browser_window=window)
        page, context = browser.browser_page, browser.browser_context
        assert page is not None and context is not None
        session = context.new_cdp_session(page)
        target = session.send("Browser.getWindowForTarget")
        self.assertEqual(target["bounds"], dict(placement._asdict(), windowState="normal"))

        def set_bounds(bounds):
            session.send("Browser.setWindowBounds", {"windowId": target["windowId"], "bounds": bounds})

        moved = dict(placement._asdict(), left=-1100)
        set_bounds(moved)
        set_bounds({"windowState": "minimized"})
        window.focus_requested.set()

        def sign_in(_page):
            self.assertFalse(window.focus_requested.is_set())
            actual = session.send("Browser.getWindowForTarget")["bounds"]
            self.assertEqual(actual, dict(moved, windowState="normal"))
            page.set_content("Create Expense Report")

        with patch("browser.oracle_login.SavedOracleLogin") as login:
            login.return_value.poll.side_effect = sign_in
            browser.wait_for_oracle_login(self.portal_url, timeout_s=60)

    def test_try_again_loads_the_portal_after_failed_navigation(self):
        self.unavailable.set()
        errors = []

        def recover(step, error):
            errors.append(str(error))
            self.unavailable.clear()
            return len(errors) == 1

        self.start_browser(on_recovery=recover)
        self.assertEqual(len(errors), 1)
        self.assertIn("Could not load Oracle", errors[0])
        self.assertEqual(self.portal_requests, 3)
