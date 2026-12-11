import os
import sys
import threading
import unittest
from types import ModuleType
from unittest.mock import Mock, patch

from web import macos_single_process_webview as launcher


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
            self.assertIn("Starting Expense Automator", webview.create_window.call_args.kwargs["html"])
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
        self.assertIn("couldn’t start", window.load_html.call_args.args[0])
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
