"""
Run pywebview on the main thread and NiceGUI/uvicorn in a worker thread so the app
looks like a native desktop application (no browser chrome).

macOS: WKWebView (one Dock icon, no Safari chrome).
Windows: Edge WebView2 (native window, no browser tabs).

NiceGUI's built-in native=True uses multiprocessing for pywebview, which duplicates
Dock icons on macOS and re-executes the frozen exe on Windows.

Set EXPENSE_AUTOMATOR_USE_BROWSER=1 to force opening in the default browser instead.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
import traceback
from typing import Any, Callable

_SERVER_RUN_PATCHED = False
_POOL_PATCHED = False
_STARTUP_TIMEOUT = 30.0

_STARTUP_PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="color-scheme" content="light dark">
<title>Expense Automator</title>
<style>
  body {{ font: 16px -apple-system, sans-serif; margin: 3rem; }}
  h1 {{ font-size: 1.4rem; }}
</style>
<h1>Expense Automator</h1><p role="status">{message}</p></html>
"""


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _is_frozen_macos() -> bool:
    if sys.platform != "darwin":
        return False
    return _is_frozen()


def patch_nicegui_skip_process_pool_on_frozen_macos() -> None:
    """NiceGUI's run.setup() creates a ProcessPoolExecutor.  On frozen builds (PyInstaller)
    this spawns workers that re-execute the frozen exe, causing duplicate Dock icons on
    macOS and re-entrant startup that kills the main process on Windows.

    We do not use NiceGUI's run.cpu_bound in this project; skipping the process pool
    avoids these problems entirely.
    """
    global _POOL_PATCHED
    if not _is_frozen() or _POOL_PATCHED:
        return

    import nicegui.run as ng_run

    def _setup_without_process_pool() -> None:
        ng_run.process_pool = None

    ng_run.setup = _setup_without_process_pool  # type: ignore[assignment]
    _POOL_PATCHED = True


def use_embedded_webview() -> bool:
    """Use pywebview on macOS only. Windows uses Edge app mode instead."""
    if sys.platform != "darwin":
        return False
    if os.environ.get("EXPENSE_AUTOMATOR_NATIVE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        return False
    if os.environ.get("EXPENSE_AUTOMATOR_USE_BROWSER", "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        return False
    from web.env_paths import is_frozen

    if is_frozen():
        return True
    return os.environ.get("EXPENSE_AUTOMATOR_EMBEDDED", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _wire_macos_about_menu(window: Any, log_error: Callable[[str], None]) -> None:
    from AppKit import NSApplication, NSObject
    from PyObjCTools import AppHelper
    from webview.errors import WebViewException

    def open_about() -> None:
        try:
            opened = window.evaluate_js(
                "(() => {"
                "const button = document.querySelector('.app-about-trigger');"
                "if (!button) return false;"
                "button.click(); return true;"
                "})()"
            )
        except WebViewException as exc:
            log_error(f"Could not open About Expense Automator: {exc}")
        else:
            if not opened:
                log_error("Could not open About Expense Automator: the app page is not ready.")

    class ExpenseAutomatorAboutTarget(NSObject):
        def showExpenseAutomatorAbout_(self, sender):
            # pywebview's JavaScript call waits for a callback on the main thread.
            threading.Thread(target=open_about, name="expense-automator-about", daemon=True).start()

    target = ExpenseAutomatorAboutTarget.alloc().init()

    def replace_standard_about() -> None:
        menu = NSApplication.sharedApplication().mainMenu()
        if menu is not None and menu.numberOfItems():
            app_menu = menu.itemAtIndex_(0).submenu()
            if app_menu is not None:
                for item in app_menu.itemArray():
                    if item.action() == "orderFrontStandardAboutPanel:":
                        item.setTarget_(target)
                        item.setAction_(b"showExpenseAutomatorAbout:")
                        return
        log_error("Could not find the default About item in the macOS app menu.")

    def on_window_shown() -> None:
        AppHelper.callAfter(replace_standard_about)

    window.events.shown += on_window_shown


def patch_nicegui_server_run(
    log_startup_error: Callable[[str], None] = logging.getLogger(__name__).error,
) -> None:
    global _SERVER_RUN_PATCHED
    if sys.platform != "darwin" or _SERVER_RUN_PATCHED:
        return

    import nicegui.server as ng_server

    _original: Callable[..., Any] = ng_server.Server.run

    def _patched(self: Any, sockets: Any = None) -> None:
        if not use_embedded_webview():
            return _original(self, sockets)

        import webview

        host = os.environ.get("NICEGUI_HOST", "127.0.0.1")
        port = int(os.environ.get("NICEGUI_PORT", "8587"))
        protocol = os.environ.get("NICEGUI_PROTOCOL", "http")
        connect_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        url = f"{protocol}://{connect_host}:{port}/"
        window = webview.create_window(
            title="Expense Automator",
            html=_STARTUP_PAGE.format(message="Starting Expense Automator…"),
            width=1280,
            height=800,
        )
        _wire_macos_about_menu(window, log_startup_error)

        def run_server() -> None:
            try:
                _original(self, sockets)
            except (Exception, SystemExit):
                log_startup_error("Local server stopped with an error:\n" + traceback.format_exc())

        # A stalled server must not keep the process alive after the window closes.
        server_thread = threading.Thread(target=run_server, name="nicegui-uvicorn", daemon=True)
        closing = threading.Event()

        def load_when_ready() -> None:
            # Uvicorn sets started after application startup and binding the socket.
            # Keep the native event loop responsive and let WebKit load the dashboard once.
            deadline = time.monotonic() + _STARTUP_TIMEOUT
            while not closing.is_set():
                if not server_thread.is_alive():
                    reason = "Local server stopped before the app window could connect."
                    break
                if self.started:
                    window.load_url(url)
                    return
                if time.monotonic() >= deadline:
                    reason = f"Local server did not start within {_STARTUP_TIMEOUT:g} seconds."
                    break
                closing.wait(0.1)
            else:
                return

            self.should_exit = True
            log_startup_error(reason)
            if not closing.is_set():
                window.load_html(_STARTUP_PAGE.format(
                    message="Expense Automator couldn’t start. Quit and reopen the app to try again. "
                    "See ~/.expense-automator/crash.log for details.",
                ))

        server_thread.start()
        try:
            webview.start(load_when_ready, private_mode=False)
        finally:
            closing.set()
            self.should_exit = True
            server_thread.join(timeout=5)

    ng_server.Server.run = _patched  # type: ignore[method-assign]
    _SERVER_RUN_PATCHED = True
