import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from types import ModuleType
from unittest.mock import Mock, patch

from playwright.sync_api import expect, sync_playwright

from keychain_credentials import KEYRING_CREDENTIALS_V1, ORACLE_CREDENTIALS
from web import macos_single_process_webview as launcher


_SERVER = """
import json
import sys
import threading
from pathlib import Path

import keyring
import keychain_credentials as credentials
from web import startup

data_dir = Path.home() / ".expense-automator"
data_dir.mkdir()
(data_dir / "preferences.json").write_text('{"keychain_consented": true}')
(data_dir / "settings.json").write_text(json.dumps({
    "legacy_url": "https://oracle.example.test/login",
    "approver": "Sample Approver",
}))
vault = {
    credentials.KEYRING_CREDENTIALS_V1: '{"openai_api_key":"synthetic-key"}',
    credentials.ORACLE_CREDENTIALS: json.dumps({
        "origin": "https://oracle.example.test:443", "username": "employee", "password": "synthetic",
    }),
}
reads = []
release_keychain = threading.Event()

def read_password(service, account):
    reads.append([account, threading.current_thread() is threading.main_thread()])
    if not release_keychain.wait(8):
        raise RuntimeError("Test did not release the mock Keychain")
    return vault.get(account)

keyring.get_password = read_password
keyring.set_password = lambda service, account, value: vault.update({account: value})
keyring.delete_password = lambda service, account: vault.pop(account, None)

import web.app as module

startup.set_progress("Checking for updates…", "Looking for the latest release.")

@module.app.get("/test/reads")
def recorded_reads():
    return reads

@module.app.post("/test/startup/{phase}")
def set_startup_phase(phase: str):
    if phase == "download":
        startup.set_progress("Downloading update…", "An update is available.", fraction=0.42)
    elif phase == "browser":
        startup.set_progress("Preparing the browser…", "This may take a few minutes.")
    elif phase == "finished":
        startup.finish_setup()
    elif phase == "release-keychain":
        release_keychain.set()

module.ui.run(host="127.0.0.1", port=int(sys.argv[1]), show=False, reload=False)
"""


class MacOSStartupTests(unittest.TestCase):
    def run_launcher(self, run_server, run_window, *, timeout=0.1):
        class Server:
            started = False
            should_exit = False
            run = run_server

        nicegui = ModuleType("nicegui")
        nicegui.server = ModuleType("nicegui.server")
        nicegui.server.Server = Server
        window = Mock()
        errors = []

        def start(on_start, *, private_mode):
            self.assertIs(threading.current_thread(), threading.main_thread())
            html = webview.create_window.call_args.kwargs["html"]
            self.assertIn("Starting Expense Automator", html)
            self.assertIn('<progress class="ea-launch-progress" max="100" aria-label="Startup progress">', html)
            self.assertFalse(private_mode)
            run_window(on_start)

        webview = ModuleType("webview")
        webview.create_window = Mock(return_value=window)
        webview.start = start
        server = Server()
        with (
            patch.dict(sys.modules, {"nicegui": nicegui, "nicegui.server": nicegui.server, "webview": webview}),
            patch.dict(os.environ, {"NICEGUI_HOST": "127.0.0.1", "NICEGUI_PORT": "9876", "NICEGUI_PROTOCOL": "http"}),
            patch.object(launcher.sys, "platform", "darwin"),
            patch.object(launcher, "use_embedded_webview", return_value=True),
            patch.object(launcher, "_SERVER_RUN_PATCHED", False),
            patch.object(launcher, "_STARTUP_TIMEOUT", timeout),
            patch.object(launcher, "_wire_macos_about_menu") as wire_about,
        ):
            launcher.patch_nicegui_server_run(errors.append)
            with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected HTTP probe")):
                server.run()
            wire_about.assert_called_once_with(window, errors.append)
        self.assertTrue(server.should_exit)
        return window, errors

    def test_window_opens_before_server_is_ready(self):
        ready = threading.Event()
        stop = threading.Event()

        def run_server(server, sockets):
            if ready.wait(2):
                server.started = True
                stop.wait(2)

        def run_window(on_start):
            ready.set()
            on_start()
            stop.set()

        window, errors = self.run_launcher(run_server, run_window, timeout=2)
        window.load_url.assert_called_once_with("http://127.0.0.1:9876/")
        window.load_html.assert_not_called()
        self.assertEqual(errors, [])

    def test_server_exit_shows_error_in_the_window(self):
        def run_server(server, sockets):
            raise SystemExit("address already in use")

        window, errors = self.run_launcher(run_server, lambda on_start: on_start())
        window.load_url.assert_not_called()
        html = window.load_html.call_args.args[0]
        self.assertIn('role="alert">Expense Automator couldn’t start', html)
        self.assertNotIn("<progress", html)
        self.assertIn("address already in use", errors[0])

    def test_startup_timeout_shows_error_in_the_window(self):
        stop = threading.Event()

        def run_server(server, sockets):
            stop.wait(2)

        def run_window(on_start):
            on_start()
            stop.set()

        window, errors = self.run_launcher(run_server, run_window)
        window.load_url.assert_not_called()
        self.assertIn("couldn’t start", window.load_html.call_args.args[0])
        self.assertIn("did not start within", errors[0])


@unittest.skipUnless(sys.platform == "darwin", "Exercises macOS startup with a fake Keychain")
class MacOSLaunchBrowserTests(unittest.TestCase):
    @contextmanager
    def launch_page(self):
        with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            base = f"http://127.0.0.1:{port}"
            env = {**os.environ, "HOME": temp}
            env.pop("OPENAI_API_KEY", None)
            with tempfile.TemporaryFile(mode="w+") as log:
                server = subprocess.Popen(
                    [sys.executable, "-c", _SERVER, str(port)],
                    cwd=Path(__file__).resolve().parents[1], env=env, stdout=log, stderr=log,
                )
                try:
                    for _ in range(100):
                        if server.poll() is not None:
                            break
                        try:
                            with urllib.request.urlopen(base + "/test/reads", timeout=1):
                                break
                        except (urllib.error.URLError, TimeoutError):
                            time.sleep(0.1)
                    else:
                        self.fail("Startup test server did not become ready")
                    if server.poll() is not None:
                        log.seek(0)
                        self.fail(log.read())
                    with sync_playwright() as pw:
                        browser = pw.chromium.launch()
                        page = browser.new_page(
                            viewport={"width": 360, "height": 540}, color_scheme="dark", reduced_motion="reduce",
                        )
                        page.route("**/*", lambda route: route.continue_()
                                   if route.request.url.startswith(base) else route.abort())
                        page.goto(base)
                        yield page, base
                finally:
                    if server.poll() is None:
                        server.terminate()
                        server.wait(timeout=5)

    def test_launch_reports_measured_progress_and_skip_does_not_touch_keychain(self):
        with self.launch_page() as (page, base):
            bar = page.get_by_role("progressbar", name="Startup progress")
            expect(page.get_by_role("heading", name="Expense Automator")).to_be_in_viewport()
            expect(bar).to_be_visible()
            expect(bar).to_have_css("animation-name", "none")
            expect(bar).to_have_js_property("position", -1)

            page.request.post(base + "/test/startup/download")
            expect(bar).to_have_attribute("value", "42")
            expect(page.get_by_text("42%", exact=True)).to_be_visible()
            page.request.post(base + "/test/startup/browser")
            expect(bar).to_have_js_property("position", -1)
            expect(page.get_by_role("dialog")).to_have_count(0)
            self.assertEqual(page.request.get(base + "/test/reads").json(), [])

            page.request.post(base + "/test/startup/finished")
            notice = page.get_by_role("dialog", name="Allow access to macOS Keychain?")
            expect(notice.get_by_text("usually the password you use to sign in", exact=False)).to_be_visible()
            expect(notice.get_by_text("Enter your Mac password only in the macOS dialog.", exact=False)).to_be_visible()
            expect(notice.get_by_role("textbox")).to_have_count(0)
            expect(bar).to_be_hidden()
            not_now = notice.get_by_role("button", name="Not now")
            expect(not_now).to_be_in_viewport(ratio=1)
            not_now.focus()
            page.keyboard.press("Tab")
            proceed = notice.get_by_role("button", name="Continue", exact=True)
            expect(proceed).to_be_focused()
            expect(proceed).to_have_css("outline-width", "2px")
            page.keyboard.press("Shift+Tab")
            expect(not_now).to_be_focused()
            page.keyboard.press("Enter")
            expect(page.get_by_role("region", name="Workspace snapshot")).to_be_visible()
            self.assertEqual(page.request.get(base + "/test/reads").json(), [])

            page.goto(base + "/settings")
            enable = page.get_by_role("button", name="Enable secure storage")
            expect(enable).to_be_visible()
            enable.click()
            expect(notice).to_be_visible()
            page.keyboard.press("Escape")
            expect(notice).to_have_count(0)
            self.assertEqual(page.request.get(base + "/test/reads").json(), [])

    def test_keychain_is_read_off_thread_only_after_continue(self):
        with self.launch_page() as (page, base):
            page.request.post(base + "/test/startup/finished")
            notice = page.get_by_role("dialog", name="Allow access to macOS Keychain?")
            expect(notice).to_be_visible()
            self.assertEqual(page.request.get(base + "/test/reads").json(), [])
            notice.get_by_role("button", name="Continue", exact=True).click()
            expect(page.get_by_role("status").filter(has_text="Waiting for macOS Keychain")).to_be_visible()
            page.request.post(base + "/test/startup/release-keychain")
            expect(page.get_by_role("region", name="Workspace snapshot")).to_be_visible()
            self.assertEqual(page.request.get(base + "/test/reads").json(), [
                [KEYRING_CREDENTIALS_V1, False], [ORACLE_CREDENTIALS, False],
            ])
