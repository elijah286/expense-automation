"""Exercise the packaged startup paths without launching an installer."""

import errno
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from browser.runtime import ensure_chromium_executable
from web.windows_startup import acquire_server_lock, server_ready


class WindowsStartupTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Requires Windows file locking")
    def test_native_lock_releases_on_close(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with acquire_server_lock(root, 8587):
                self.assertIsNone(acquire_server_lock(root, 8587))
            with acquire_server_lock(root, 8587) as lock:
                self.assertFalse(lock.closed)

    def test_second_launch_yields_to_lock_owner(self):
        crt = Mock()
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, {"msvcrt": crt}):
            with acquire_server_lock(Path(directory), 8587) as lock:
                crt.locking.assert_called_once_with(lock.fileno(), crt.LK_NBLCK, 1)
                crt.locking.side_effect = PermissionError(errno.EACCES, "locked")
                self.assertIsNone(acquire_server_lock(Path(directory), 8587))
                crt.locking.side_effect = OSError(errno.EIO, "disk error")
                with self.assertRaises(OSError):
                    acquire_server_lock(Path(directory), 8587)

    @patch("web.windows_startup.http.client.HTTPConnection")
    def test_probe_ignores_unrelated_services_and_avoids_reopening_during_setup(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b"<html>Another server</html>"
        self.assertFalse(server_ready(8587))
        response.read.return_value = b'{"app":"expense-automator","starting":true}'
        self.assertTrue(server_ready(8587))
        self.assertFalse(server_ready(8587, allow_starting=False))
        response.read.return_value = b'{"app":"expense-automator","starting":false}'
        self.assertTrue(server_ready(8587, allow_starting=False))
        connection.return_value.request.assert_called_with("GET", "/api/desktop-ready")

    def test_missing_playwright_files_cannot_relaunch_the_frozen_app(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("playwright.__file__", str(Path(directory) / "__init__.py")),
            patch.object(sys, "frozen", True, create=True),
            patch("subprocess.run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "bundled Playwright installer"):
                ensure_chromium_executable(str(Path(directory) / "chrome.exe"))
            run.assert_not_called()

    def test_chromium_installer_has_no_console_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            driver = root / "driver"
            (driver / "package").mkdir(parents=True)
            (driver / "node.exe").touch()
            (driver / "package" / "cli.js").touch()
            chrome = root / "chrome.exe"
            with (
                patch("playwright.__file__", str(root / "__init__.py")),
                patch.object(sys, "platform", "win32"),
                patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
                patch("subprocess.run", side_effect=lambda *a, **kw: chrome.touch()) as run,
            ):
                self.assertEqual(ensure_chromium_executable(str(chrome)), str(chrome))
                self.assertEqual(run.call_args.args[0][0], str(driver / "node.exe"))
                self.assertEqual(run.call_args.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
