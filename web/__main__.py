"""Allow running with: python3 -m web"""

from __future__ import annotations

import logging
import multiprocessing
import os
import shutil
import sys
import threading
import time
from pathlib import Path

if __name__ == "__main__":
    multiprocessing.freeze_support()

    if "--check-receipt-ocr" in sys.argv:
        # Fail the build before producing an installer with missing native libraries or data.
        try:
            from receipt_ocr_check import check_ocr
            check_ocr()
        except Exception:
            if sys.stderr:
                import traceback
                traceback.print_exc()
            sys.exit(1)
        sys.exit(0)

    # --- Bulletproof crash logging (stdlib only, no project imports) ---
    import traceback as _tb
    _CRASH_LOG = None
    if getattr(sys, "frozen", False):
        try:
            _log_dir = Path.home() / ".expense-automator"
            _log_dir.mkdir(parents=True, exist_ok=True)
            _CRASH_LOG = _log_dir / "crash.log"
            with open(_CRASH_LOG, "a") as _f:
                _f.write(f"\n{'='*60}\nApp starting  platform={sys.platform}  frozen=True\n")
        except Exception:
            pass

    def _crash_write(msg: str) -> None:
        if _CRASH_LOG:
            try:
                with open(_CRASH_LOG, "a") as f:
                    f.write(msg + "\n")
            except Exception:
                pass

    # Install global exception hook so ANY unhandled crash is logged
    _orig_excepthook = sys.excepthook
    def _crash_excepthook(exc_type, exc_value, exc_tb):
        _crash_write("CRASH:\n" + "".join(_tb.format_exception(exc_type, exc_value, exc_tb)))
        _orig_excepthook(exc_type, exc_value, exc_tb)
    sys.excepthook = _crash_excepthook

    def _install_playwright_chromium() -> None:
        """Install Chromium through the same locked path used by automation."""
        from browser.runtime import ensure_chromium_executable
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright_instance:
            ensure_chromium_executable(playwright_instance.chromium.executable_path)

    from dotenv import load_dotenv

    from web import startup
    from web.env_paths import env_file_paths, is_frozen, user_data_dir

    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(user_data_dir() / "ms-playwright"))

    def _prepare_playwright_browsers() -> bool:
        """Select a bundled browser if present; return whether Chromium needs installing."""
        # Also check bundled locations (legacy installs that still ship Chromium).
        exe = Path(sys.executable).resolve()
        bundled: list[Path] = [exe.parent / "ms-playwright"]
        if sys.platform == "darwin" and exe.parent.name == "MacOS":
            bundled.insert(0, exe.parent.parent / "Resources" / "ms-playwright")
        if hasattr(sys, "_MEIPASS"):
            bundled.append(Path(sys._MEIPASS) / "ms-playwright")
        for p in bundled:
            if p.is_dir():
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(p)
                return False

        # No bundled Chromium — download on demand into ~/.expense-automator/ms-playwright.
        # Check that the *correct* Chromium revision exists, not just any old one.
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright_instance:
            return not Path(playwright_instance.chromium.executable_path).is_file()

    def _run_launch_setup() -> None:
        from web.updater import (
            auto_update_attempts,
            check_for_update,
            clear_update_attempts,
            download_update,
            record_update_attempt,
        )
        log = logging.getLogger("expense_automator")

        # --- Phase 1: Check for updates ---
        try:
            info = check_for_update(_VERSION)
        except (OSError, ValueError, TypeError) as exc:
            log.warning("Update check failed: %s", exc)
            startup.warn("Could not check for updates. Running the installed version.")
            info = None

        # --- Phase 2: Download & apply update if available ---
        if not info:
            # Up to date (this also covers a just-completed update): reset the
            # loop guard so a future update starts with a clean attempt count.
            clear_update_attempts()
        elif is_frozen():
            is_mac = sys.platform == "darwin"
            is_win = sys.platform == "win32"
            asset_url = info.get("macos_url", "") if is_mac else info.get("windows_url", "")
            target_ver = info.get("version", "")
            if asset_url and (is_mac or is_win):
                # Loop guard: a failed installer (e.g. a Windows "reverting
                # install") otherwise makes the app re-download and re-run the
                # installer on every launch forever. After a couple of failed
                # attempts at the SAME version, stop auto-applying and just run.
                MAX_AUTO_ATTEMPTS = 2
                prior_attempts = auto_update_attempts(target_ver, _VERSION)
                if prior_attempts >= MAX_AUTO_ATTEMPTS:
                    log.warning(
                        "Skipping auto-update to v%s after %d attempt(s); running "
                        "current version. Update manually if needed.",
                        target_ver, prior_attempts,
                    )
                    startup.warn(
                        f"Automatic update to v{target_ver} did not complete after "
                        f"{prior_attempts} attempts. Please update manually."
                    )
                else:
                    record_update_attempt(target_ver, _VERSION)
                    download_message = "Downloading update…"
                    download_detail = f"Version {target_ver} will install automatically."
                    startup.set_progress(download_message, download_detail)
                    try:
                        def _on_progress(downloaded, total):
                            if total > 0:
                                startup.set_progress(
                                    download_message, download_detail, fraction=min(downloaded / total, 1.0),
                                )

                        log.info(
                            "Downloading update v%s (attempt %d of %d)...",
                            target_ver, prior_attempts + 1, MAX_AUTO_ATTEMPTS,
                        )
                        installer_path = download_update(asset_url, on_progress=_on_progress)
                        startup.set_progress("Installing update…", "The app will restart automatically.")

                        if is_mac:
                            from web.updater import apply_macos_update
                            log.info("Applying macOS update...")
                            apply_macos_update(installer_path)
                        else:
                            from web.updater import apply_windows_update
                            log.info("Applying Windows update...")
                            apply_windows_update(installer_path)

                        time.sleep(1)
                        os._exit(0)  # Force-quit so updater script can replace the app
                    except (OSError, ValueError, RuntimeError) as exc:
                        log.error("Auto-update failed: %s", exc)
                        startup.warn("Automatic update failed. Try checking for updates again from About.")

        # --- Phase 3: Download Chromium if needed ---
        if is_frozen():
            from playwright.sync_api import Error as PlaywrightError

            startup.set_progress("Checking the browser engine…", "Preparing the browser used for Oracle.")
            try:
                if _prepare_playwright_browsers():
                    startup.set_progress(
                        "Setting up the browser for Oracle…",
                        "The first download can take a few minutes.",
                    )
                    log.info("Starting Chromium download...")
                    _install_playwright_chromium()
                    log.info("Chromium download complete.")
            except (OSError, RuntimeError, PlaywrightError) as exc:
                log.error("Chromium setup failed: %s", exc)
                startup.warn("Browser setup failed. Oracle automation will retry when you use it.")

    def _background_launch_setup() -> None:
        try:
            _run_launch_setup()
        finally:
            startup.finish_setup()

    _env_file, _env_example = env_file_paths()
    if is_frozen():
        user_data_dir().mkdir(parents=True, exist_ok=True)

    if not _env_file.exists() and _env_example is not None and _env_example.exists():
        shutil.copy(_env_example, _env_file)

    load_dotenv(_env_file)

    WEB_PORT = int(os.environ.get("NICEGUI_PORT", "8587"))
    _windows_desktop = sys.platform == "win32" and is_frozen()

    # macOS frozen: embedded pywebview on main thread (native window, no Safari).
    # Windows frozen: launch Edge/Chrome in app mode (chromeless window).
    # Override with EXPENSE_AUTOMATOR_USE_BROWSER=1 to force default browser.
    _use_native = os.environ.get("EXPENSE_AUTOMATOR_NATIVE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    _use_browser = os.environ.get("EXPENSE_AUTOMATOR_USE_BROWSER", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    # On Windows frozen builds, launch Edge in app mode for a professional look
    _win_app_mode = _windows_desktop and not _use_native and not _use_browser

    def _open_edge_app_mode():
        """Launch Edge or Chrome in --app mode (chromeless window)."""
        import subprocess as _sp
        url = f"http://127.0.0.1:{WEB_PORT}/"
        deadline = time.monotonic() + 30.0
        while not server_ready(WEB_PORT):
            if time.monotonic() >= deadline:
                _crash_write("Desktop server did not become ready within 30 seconds")
                return
            time.sleep(0.2)

        # Try Edge first (available on all modern Windows), then Chrome
        edge_paths = [
            os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
            os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
            os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
        ]
        chrome_paths = [
            os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
        ]
        # Use a dedicated user-data-dir so the app window is separate from normal browsing
        from web.env_paths import user_data_dir
        app_profile = user_data_dir() / "edge-app-profile"
        app_profile.mkdir(parents=True, exist_ok=True)

        for browser_path in edge_paths + chrome_paths:
            if os.path.isfile(browser_path):
                _crash_write(f"Launching app-mode browser: {browser_path}")
                _sp.Popen(
                    [
                        browser_path,
                        f"--app={url}",
                        f"--user-data-dir={app_profile}",
                        "--window-size=1280,800",
                        "--disable-features=TranslateUI",
                        "--disable-sync",
                        "--no-first-run",
                    ],
                    stdout=_sp.DEVNULL,
                    stderr=_sp.DEVNULL,
                    creationflags=_sp.DETACHED_PROCESS | _sp.CREATE_NO_WINDOW,
                )
                return
        # Fallback: open default browser normally
        import webbrowser
        webbrowser.open(url)

    if _windows_desktop:
        from web.windows_startup import acquire_server_lock, server_ready

        # Claim the port before initializing services or starting an updater.
        # Windows releases this file lock automatically on process exit.
        _server_lock = acquire_server_lock(user_data_dir(), WEB_PORT)
        if _server_lock is None:
            # Edge can close while the local server stays alive. Reopen that
            # server on a later launch and leave an in-flight launch alone.
            if server_ready(WEB_PORT, allow_starting=False):
                if _win_app_mode:
                    _open_edge_app_mode()
                else:
                    import webbrowser
                    webbrowser.open(f"http://127.0.0.1:{WEB_PORT}/")
            sys.exit(0)

    _crash_write("Step: importing web.app")
    from web.app import _VERSION, _kill_existing_on_port  # noqa: E402 — triggers page registration

    _crash_write("Step: importing macos_single_process_webview")
    from web.macos_single_process_webview import (  # noqa: E402
        patch_nicegui_server_run,
        patch_nicegui_skip_process_pool_on_frozen_macos,
        use_embedded_webview,
    )

    patch_nicegui_skip_process_pool_on_frozen_macos()
    patch_nicegui_server_run(_crash_write)

    _crash_write("Step: importing nicegui")
    from nicegui import app, ui  # noqa: E402

    if _windows_desktop:
        @app.get("/api/desktop-ready")
        async def desktop_ready():
            return {"app": "expense-automator", "starting": startup.get_progress() is not None}
    else:
        _kill_existing_on_port(WEB_PORT)

    _crash_write(f"Step: starting NiceGUI on port {WEB_PORT}")

    # Resolve the app icon for use as favicon
    _favicon: str | Path = "💰"
    if is_frozen():
        _icon_path = Path(sys.executable).parent / "icons" / "ExpenseAutomator.ico"
        if not _icon_path.exists() and hasattr(sys, "_MEIPASS"):
            _icon_path = Path(sys._MEIPASS) / "icons" / "ExpenseAutomator.ico"
        if _icon_path.exists():
            _favicon = _icon_path
    else:
        _dev_icon = Path(__file__).resolve().parent.parent / "packaging" / "icons" / "ExpenseAutomator.ico"
        if _dev_icon.exists():
            _favicon = _dev_icon

    _run_kw: dict = {
        "title": "Expense Automator",
        "port": WEB_PORT,
        "reload": False,
        "favicon": _favicon,
    }

    # Start background launch setup (update check + Chromium download).
    startup.set_progress("Checking for updates…", "Looking for the latest release.")
    threading.Thread(target=_background_launch_setup, name="launch-setup", daemon=True).start()

    _crash_write(f"Step: calling ui.run (webview={use_embedded_webview()}, native={_use_native}, win_app={_win_app_mode})")
    if use_embedded_webview():
        ui.run(
            **_run_kw,
            show=False,
            native=False,
            host="127.0.0.1",
        )
    elif _win_app_mode:
        # Launch Edge in app mode from a background thread, server runs on main thread
        threading.Thread(target=_open_edge_app_mode, daemon=True).start()
        ui.run(
            **_run_kw,
            show=False,
            native=False,
            host="127.0.0.1",
        )
    elif _use_native:
        ui.run(
            **_run_kw,
            native=True,
            window_size=(1280, 800),
        )
    else:
        ui.run(
            **_run_kw,
            show=True,
            host="127.0.0.1",
        )
