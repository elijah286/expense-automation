"""
Headless Oracle transaction scraper.

Launches Chromium via Playwright CDP, navigates Oracle iExpenses,
creates a temporary expense report, scrapes all credit-card rows from
Step 2, and cancels the wizard before returning the verified snapshot.

Designed to be called from the web server without any Tk dependency.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Frame,
    Locator,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from browser.reliability import (
    OracleOperationCancelled,
    OracleRecovery,
    RetryPolicy,
    execute_with_retry,
    is_transient_error,
)
from browser.runtime import BrowserWindow, ensure_chromium_executable
from browser_automation import normalize_currency_code
from matching.location import merchant_location

APP_DIR = Path.home() / ".expense-automator"
CHROMIUM_USER_DATA = APP_DIR / "chromium-profile"

_EXPENSE_TABLE_NEXT_NAME = re.compile(
    r"^\s*Next\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)\s*$",
    re.IGNORECASE,
)
_EXPENSE_TABLE_NEXT_NAME_LOOSE = re.compile(
    r"Next\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)\b",
    re.IGNORECASE,
)
_EXPENSE_TABLE_PREV_NAME = re.compile(
    r"^\s*Previous\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)\s*$",
    re.IGNORECASE,
)
_EXPENSE_TABLE_PREV_NAME_LOOSE = re.compile(
    r"Previous\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)\b",
    re.IGNORECASE,
)


def _blob_shows_wizard_step(blob: str, step: int, total: int = 6) -> bool:
    if not blob or step < 1:
        return False
    for t in sorted({total, 5, 6}):
        if step > t:
            continue
        if f"Step {step} of {t}" in blob:
            return True
        compact = re.sub(r"\s+", "", blob)
        if f"Step{step}of{t}" in compact:
            return True
        if re.search(rf"(?<![0-9]){step}\s+of\s+{t}(?![0-9])", blob):
            return True
    return False


def _frame_inner_text_has_approver_label(blob: str) -> bool:
    return bool(blob and re.search(r"\bapprovers?\b", blob, re.IGNORECASE))


StatusCallback = Callable[[str], None]
T = TypeVar("T")

_ORACLE_LOGGED_IN_MARKERS = (
    "Update Expense Reports",
    "Create Expense Report",
    "Expenses Home",
    "Track Submitted",
    "Logged In As",
    # Broader Oracle EBS post-login markers (user may land on home page)
    "Navigator",
    "Home Page",
    "Oracle Applications",
    "Responsibilities",
    "Preferences",
    "Notifications",
)


class TransactionScraper:
    """Headless Oracle iExpenses transaction scraper driven by Playwright."""

    def __init__(
        self, *, on_status: StatusCallback | None = None, nav_menu_label: str = "",
        on_recovery: OracleRecovery | None = None,
        get_approver: Callable[[], str] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        browser_window: BrowserWindow | None = None,
    ) -> None:
        self._on_status = on_status or (lambda _msg: None)
        self._on_recovery = on_recovery
        self._get_approver = get_approver
        self._cancel_check = cancel_check
        self._browser_window = browser_window
        self._approver_search_cleared = False
        self._nav_menu_label = nav_menu_label or "iExpenses"
        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.browser_context: BrowserContext | None = None
        self.browser_page: Page | None = None
        self._chromium_proc: subprocess.Popen[bytes] | None = None
        self._cdp_http_url: str | None = None
        self._oracle_login_started = False
        self._scraped_expense_lines: list[dict[str, Any]] = []
        self._step2_credit_card_frame: Frame | None = None
        # Real expense-type option labels scraped from the Oracle Step 3
        # dropdowns during a run (empty until captured).
        self.scraped_expense_type_options: list[str] = []

    def set_status(self, msg: str) -> None:
        self._on_status(msg)

    def _request_recovery(self, step: str, error: Exception) -> bool:
        if self._on_recovery is None:
            return False
        if not self._on_recovery(step, error):
            raise OracleOperationCancelled("Oracle operation cancelled.") from error
        return True

    def _oracle_checkpoint(self, step: str, action: Callable[[], T]) -> T:
        while True:
            if self._cancel_check and self._cancel_check():
                raise OracleOperationCancelled("Oracle operation cancelled.")
            try:
                return action()
            except OracleOperationCancelled:
                raise
            except Exception as exc:
                if not self._request_recovery(step, exc):
                    raise

    def _set_oracle_approver(self, fallback: str) -> None:
        attempted: str | None = None

        def apply() -> None:
            nonlocal attempted
            if self._wizard_any_frame_on_step(2):
                return
            approver = self._get_approver() if self._get_approver else fallback
            approver = re.sub(r"\s+", " ", approver.strip())
            if not approver:
                raise RuntimeError("Set the Oracle approver display name in Settings.")
            self.set_status(f"Setting approver: {approver}…")
            manual_retry = attempted == approver and self._approver_search_cleared
            attempted = approver
            if not self.fill_approver_in_any_frame(approver, accept_browser_value=manual_retry):
                raise RuntimeError(
                    f"Oracle approver '{approver}' could not be verified. Save the exact display "
                    "name in Settings, or select the correct approver in Chromium."
                )

        self._oracle_checkpoint("General Information: Approver", apply)

    # ------------------------------------------------------------------
    # Connectivity check
    # ------------------------------------------------------------------

    _CHROMIUM_ATTACH_TIMEOUT_MS = 10_000
    _UNREACHABLE_INDICATORS = (
        "ERR_NAME_NOT_RESOLVED",
        "ERR_CONNECTION_REFUSED",
        "ERR_CONNECTION_TIMED_OUT",
        "ERR_TIMED_OUT",
        "ERR_INTERNET_DISCONNECTED",
        "ERR_NETWORK_CHANGED",
        "ERR_ADDRESS_UNREACHABLE",
        "ERR_SSL_PROTOCOL_ERROR",
        "ERR_CERT_",
        "DNS_PROBE_FINISHED",
        "This site can't be reached",
        "Unable to connect",
    )

    def _oracle_document_loaded(self, page: Page) -> bool:
        if not page.url.startswith(("https://", "http://")):
            return False
        body = page.text_content("body", timeout=5000) or ""
        return not any(indicator in body for indicator in self._UNREACHABLE_INDICATORS)

    def _ensure_oracle_page_loaded(self, portal_url: str) -> None:
        page = self.browser_page
        if page is None or page.is_closed():
            raise RuntimeError("Chromium closed before Oracle opened. Choose Try Again to reopen it.")
        message = (
            "Could not load Oracle in Chromium. Check your VPN and the portal URL in Settings, "
            "then choose Try Again."
        )
        try:
            if self._oracle_document_loaded(page):
                return
            self.set_status("Opening the Oracle portal in Chromium…")
            page.goto(portal_url, wait_until="domcontentloaded", timeout=20_000)
            if self._oracle_document_loaded(page):
                return
        except PlaywrightError as exc:
            if page.is_closed():
                raise RuntimeError("Chromium closed before Oracle opened. Choose Try Again to reopen it.") from exc
            detail = exc.message.partition("\n")[0]
            raise RuntimeError(f"{message} {detail}") from exc
        raise RuntimeError(message)

    # ------------------------------------------------------------------
    # Page-readiness helpers (Oracle EBS is slow / iframe-heavy)
    # ------------------------------------------------------------------

    _ORACLE_DOM_STABLE_JS = """
() => {
  const sig = () => {
    let n = 0;
    const walk = (root) => {
      n += root.querySelectorAll('*').length;
      for (const f of root.querySelectorAll('iframe')) {
        try { walk(f.contentDocument); } catch(e) {}
      }
    };
    try { walk(document); } catch(e) {}
    return n;
  };
  return sig();
}
"""

    def _wait_for_oracle_page_stable(
        self,
        *,
        timeout_s: float = 20.0,
        settle_ms: int = 800,
        poll_ms: int = 300,
    ) -> None:
        """Wait until the Oracle page DOM stops changing and the network is
        quiet.

        Oracle EBS renders via server round-trips and nested iframes.  Fixed
        delays are unreliable because page weight varies.  This method polls
        the total element count across all frames and waits until it stays
        constant for *settle_ms* milliseconds, or *timeout_s* elapses.

        It also attempts a Playwright ``networkidle`` wait (best-effort) so
        that pending XHR / resource loads finish before we proceed.
        """
        if not self.browser_page:
            return

        try:
            self.browser_page.wait_for_load_state(
                "domcontentloaded", timeout=min(timeout_s * 1000, 10_000)
            )
        except Exception:
            pass

        try:
            self.browser_page.wait_for_load_state(
                "networkidle", timeout=min(timeout_s * 1000, 10_000)
            )
        except Exception:
            pass

        deadline = time.monotonic() + timeout_s
        prev_count: int | None = None
        stable_since: float | None = None

        while time.monotonic() < deadline:
            try:
                count = self.browser_page.evaluate(self._ORACLE_DOM_STABLE_JS)
            except Exception:
                count = -1

            if count == prev_count and count > 0:
                if stable_since is None:
                    stable_since = time.monotonic()
                elif (time.monotonic() - stable_since) * 1000 >= settle_ms:
                    return
            else:
                stable_since = None
                prev_count = count

            self.browser_page.wait_for_timeout(poll_ms)

    # ------------------------------------------------------------------
    # Browser lifecycle
    # ------------------------------------------------------------------

    @staticmethod
    def _find_free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    @staticmethod
    def _wait_cdp_http_ready(http_base: str, timeout: float = 45.0, proc: subprocess.Popen | None = None) -> None:
        version_url = http_base.rstrip("/") + "/json/version"
        deadline = time.monotonic() + timeout
        last_exc: BaseException | None = None
        while time.monotonic() < deadline:
            # Fail fast if the Chromium process crashed
            if proc is not None and proc.poll() is not None:
                raise RuntimeError(
                    f"Chromium process exited with code {proc.returncode} "
                    f"before CDP became ready at {http_base}"
                )
            try:
                with urllib.request.urlopen(version_url, timeout=2) as resp:
                    if resp.status == 200:
                        return
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
            time.sleep(0.2)
        raise RuntimeError(f"Chromium CDP did not become ready at {http_base} ({last_exc})")

    def _spawn_chromium(self, initial_url: str = "about:blank") -> str:
        CHROMIUM_USER_DATA.mkdir(parents=True, exist_ok=True)
        # Clean up stale profile locks from crashed instances
        self._cleanup_stale_profile()
        port = self._find_free_port()
        http_base = f"http://127.0.0.1:{port}"
        if not self.playwright:
            self.playwright = sync_playwright().start()
        exe = ensure_chromium_executable(self.playwright.chromium.executable_path)
        bounds = self._browser_window.bounds if self._browser_window else None
        args = [
            exe,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={CHROMIUM_USER_DATA}",
            "--no-first-run",
            "--no-default-browser-check",
            "--use-mock-keychain",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-extensions",
            *(
                (f"--window-position={bounds.left},{bounds.top}", f"--window-size={bounds.width},{bounds.height}")
                if bounds is not None else ()
            ),
            *(
                ()
                if os.environ.get("AUTOMATED_EXPENSES_CHROMIUM_ENABLE_GPU", "").strip() in ("1", "true", "yes")
                else ("--disable-gpu",)
            ),
            initial_url,
        ]
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._chromium_proc = proc
        self._wait_cdp_http_ready(http_base, proc=proc)
        self._cdp_http_url = http_base
        return http_base

    def _cleanup_stale_profile(self) -> None:
        """Remove stale lock files and kill zombie Chromium processes using our profile."""
        # Remove SingletonLock / SingletonSocket / SingletonCookie if the
        # owning process is no longer alive.
        for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            lock = CHROMIUM_USER_DATA / lock_name
            if not lock.exists():
                continue
            # SingletonLock is a symlink whose target encodes the PID
            pid = self._pid_from_singleton_lock(lock)
            if pid is not None and self._process_alive(pid):
                # The owning Chromium is still alive — kill it so we can
                # take over the profile cleanly.
                try:
                    os.kill(pid, signal.SIGTERM)
                    # Give it a moment to exit
                    for _ in range(20):
                        if not self._process_alive(pid):
                            break
                        time.sleep(0.1)
                    else:
                        os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                lock.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _pid_from_singleton_lock(lock: Path) -> int | None:
        """Extract the PID encoded in a Chromium SingletonLock symlink target."""
        try:
            target = os.readlink(lock)
            # Format is "hostname-PID" (e.g. "MyMac.local-12345")
            parts = target.rsplit("-", 1)
            if len(parts) == 2:
                return int(parts[1])
        except (OSError, ValueError):
            pass
        return None

    @staticmethod
    def _process_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def _attach_to_cdp(self, http_base: str, target_url: str) -> None:
        if not self.playwright:
            self.playwright = sync_playwright().start()

        def _connect() -> Browser:
            assert self.playwright is not None
            return self.playwright.chromium.connect_over_cdp(
                http_base, timeout=self._CHROMIUM_ATTACH_TIMEOUT_MS, slow_mo=0, is_local=True,
            )

        self.browser = execute_with_retry(
            _connect,
            policy=RetryPolicy(max_attempts=5, initial_backoff_s=0.6),
            transient_predicate=lambda exc: not isinstance(exc, PlaywrightTimeoutError) and is_transient_error(exc),
        )
        ctx = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        self.browser_context = ctx
        pages = ctx.pages
        page = next((p for p in pages if p.url.rstrip("/") == target_url.rstrip("/")), None)
        if page is None:
            page = pages[0] if pages else ctx.new_page()
        self.browser_page = page
        for p in list(ctx.pages):
            if p != page:
                try:
                    if not p.is_closed():
                        p.close()
                except Exception:
                    pass
        self._present_browser_window(position=True)

    def _present_browser_window(self, *, position: bool = False) -> None:
        window, page, context = self._browser_window, self.browser_page, self.browser_context
        if window is None or page is None or context is None:
            return
        window.focus_requested.clear()

        try:
            session = context.new_cdp_session(page)
            try:
                target = session.send("Browser.getWindowForTarget")
                window_id = target["windowId"]
                state = target["bounds"].get("windowState")
                bounds = window.bounds if position else None
                if state == "minimized" or (bounds is not None and state != "normal"):
                    session.send(
                        "Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": "normal"}}
                    )
                if bounds is not None:
                    session.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": bounds._asdict()})
            finally:
                session.detach()
        except PlaywrightError as exc:
            detail = exc.message.partition("\n")[0]
            self.set_status(f"Could not adjust the Chromium window: {detail}")

        try:
            page.bring_to_front()
        except PlaywrightError as exc:
            detail = exc.message.partition("\n")[0]
            self.set_status(f"Could not bring Chromium forward: {detail}")
        self._activate_macos_chromium()

    def _activate_macos_chromium(self) -> None:
        if sys.platform != "darwin" or self._chromium_proc is None:
            return
        try:
            from AppKit import NSApplicationActivateIgnoringOtherApps, NSRunningApplication
        except ImportError as exc:
            self.set_status(f"macOS window activation unavailable: {exc}. Select Chromium in the Dock.")
            return
        chromium = NSRunningApplication.runningApplicationWithProcessIdentifier_(self._chromium_proc.pid)
        if chromium is None or chromium.isActive():
            return
        chromium.unhide()
        if not chromium.activateWithOptions_(NSApplicationActivateIgnoringOtherApps):
            self.set_status("macOS did not bring Chromium forward. Select Chromium in the Dock.")

    def open_browser(self, url: str) -> None:
        http_base = self._spawn_chromium(initial_url=url)
        try:
            self._attach_to_cdp(http_base, url)
        except PlaywrightTimeoutError:
            # CDP can be reachable while Playwright is still waiting for the first page to commit.
            self.set_status("Chromium's startup page did not initialize. Restarting Chromium once…")
            self.close_browser()
            self._attach_to_cdp(self._spawn_chromium(), url)
        self._ensure_oracle_page_loaded(url)

    def _open_oracle_browser(self, url: str) -> None:
        def open_or_retry() -> None:
            if self.browser_page is None or self.browser_page.is_closed():
                proc = self._chromium_proc
                if self._cdp_http_url and proc is not None and proc.poll() is None:
                    self._attach_to_cdp(self._cdp_http_url, url)
                else:
                    self.close_browser()
                    self.set_status(f"Launching Chromium → {url}")
                    self.open_browser(url)
                    return
            self._ensure_oracle_page_loaded(url)

        self._oracle_checkpoint("Open Oracle in Chromium", open_or_retry)

    def _reconnect_to_cdp(self, http_base: str) -> bool:
        """Reconnect Playwright to an existing Chromium CDP endpoint.

        Unlike ``_attach_to_cdp`` this does **not** navigate to a new URL,
        preserving whatever page state the browser is currently showing.
        Returns True when a usable page was found.
        """
        try:
            if not self.playwright:
                self.playwright = sync_playwright().start()
            self.browser = self.playwright.chromium.connect_over_cdp(
                http_base, slow_mo=0, is_local=True
            )
            ctx = self.browser.contexts[0] if self.browser.contexts else None
            if not ctx or not ctx.pages:
                self._detach_playwright()
                return False
            self.browser_context = ctx
            self.browser_page = ctx.pages[0]
            self._cdp_http_url = http_base
            return True
        except Exception:
            self._detach_playwright()
            return False

    def _detach_playwright(self) -> None:
        """Disconnect Playwright from Chromium without killing the browser process."""
        if self.browser:
            try:
                self.browser.close()
            except Exception:
                pass
            self.browser = None
            self.browser_context = None
            self.browser_page = None
        if self.playwright:
            try:
                self.playwright.stop()
            except Exception:
                pass
            self.playwright = None
        self._chromium_proc = None

    def close_browser(self) -> None:
        if self.browser:
            try:
                self.browser.close()
            except Exception:
                pass
            self.browser = None
            self.browser_context = None
            self.browser_page = None
        if self.playwright:
            try:
                self.playwright.stop()
            except Exception:
                pass
            self.playwright = None
        proc = self._chromium_proc
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=4)
            self._chromium_proc = None
        self._cdp_http_url = None

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    def _oracle_shell_ready(self) -> bool:
        """True when the iExpenses shell (or wizard) is visible — past the login screen."""
        if not self.browser_page:
            return False
        markers = list(_ORACLE_LOGGED_IN_MARKERS)
        if self._nav_menu_label:
            markers.append(self._nav_menu_label)
        for m in markers:
            if self._body_contains_text(m):
                return True
        if self._wizard_any_frame_on_step(1) or self._wizard_any_frame_on_step(2):
            return True
        return False

    def wait_for_oracle_login(self, portal_url: str, *, timeout_s: float | None = None) -> None:
        """Try saved sign-in once, then wait for the authenticated shell (including MFA)."""
        from browser.oracle_login import SavedOracleLogin

        if not self.browser_page:
            raise RuntimeError("Browser page not available.")
        raw = (os.environ.get("AUTOMATED_EXPENSES_MANUAL_LOGIN_TIMEOUT_S") or "").strip()
        if timeout_s is None:
            try:
                timeout_s = float(raw) if raw else 1200.0
            except ValueError:
                timeout_s = 1200.0
        timeout_s = max(60.0, float(timeout_s))

        waiting = False
        login: SavedOracleLogin | None = None
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._cancel_check and self._cancel_check():
                raise OracleOperationCancelled("Oracle operation cancelled.")
            if self._oracle_shell_ready():
                self._wait_for_oracle_page_stable(settle_ms=500)
                self.set_status("Oracle session detected — continuing automation…")
                return
            if not waiting:
                self.set_status(
                    "[LOGIN_REQUIRED] Waiting for Oracle sign-in (complete MFA in Chromium if prompted)…"
                )
                if not self._oracle_login_started:
                    login = SavedOracleLogin(portal_url, self.set_status)
                    self._oracle_login_started = True
                waiting = True
            if self._browser_window and self._browser_window.focus_requested.is_set():
                self._present_browser_window()
            if login is not None:
                login.poll(self.browser_page)
            self.browser_page.wait_for_timeout(400)

        raise RuntimeError(
            "Timed out waiting for Oracle login. Sign in in the Chromium window, then try again."
        )

    def _oracle_scrape_scope(self, portal_url: str) -> str:
        """Identify the authenticated Oracle account, not the optional saved login."""
        accounts: set[str] = set()
        if self.browser_page:
            for frame in self.browser_page.frames:
                try:
                    values = frame.evaluate(r"""
() => {
  const pattern = /^\s*logged\s+in\s+as(?:\s*:\s*|\s+)([^\t\n:]{1,100})\s*$/i;
  const matches = Array.from(document.querySelectorAll('span, td, tr, div, p, label'))
    .filter(el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible')
    .map(el => [el, (el.innerText || '').match(pattern)])
    .filter(([, match]) => match && match[1].trim());
  return matches.filter(([el]) => !matches.some(([other]) => el !== other && el.contains(other)))
    .map(([, match]) => match[1]);
}
""")
                except PlaywrightError:
                    continue
                accounts.update(" ".join(value.split()).casefold() for value in values)
        if len(accounts) != 1:
            raise RuntimeError(
                "Could not verify the signed-in Oracle account. Open Expenses Home in Chromium "
                "so that Oracle shows 'Logged In As', then retry."
            )
        scope = (portal_url, " ".join(self._nav_menu_label.split()).casefold(), accounts.pop())
        return hashlib.sha256(json.dumps(scope).encode("utf-8")).hexdigest()

    # ------------------------------------------------------------------
    # Generic Oracle frame helpers
    # ------------------------------------------------------------------

    def _body_contains_text(self, needle: str) -> bool:
        if not self.browser_page or not needle:
            return False
        nl = needle.lower()
        for frame in self.browser_page.frames:
            try:
                blob = frame.evaluate("() => (document.body && document.body.innerText) || ''") or ""
                if nl in blob.lower():
                    return True
            except Exception:
                continue
        return False

    def _wizard_any_frame_on_step(self, step: int, total: int = 6) -> bool:
        if not self.browser_page or step < 1:
            return False
        for frame in self.browser_page.frames:
            try:
                blob = frame.evaluate(
                    "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                )
                if _blob_shows_wizard_step(blob or "", step, total):
                    return True
            except Exception:
                continue
        return False

    def _oracle_validation_errors(self) -> list[str]:
        if not self.browser_page:
            raise RuntimeError("Browser page not available.")
        errors: list[str] = []
        for frame in self.browser_page.frames:
            messages = frame.evaluate("""
() => {
  const errors = [];
  for (const heading of document.querySelectorAll('h1,h2,[role=heading]')) {
    if (!/^error$/i.test(heading.innerText.trim()) || !heading.getClientRects().length) continue;
    let found = false;
    for (let parent = heading.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
      const messages = Array.from(parent.querySelectorAll('div.x47,[role=alert]'))
            .filter(e => e.getClientRects().length).map(e => e.innerText.trim()).filter(Boolean);
      if (messages.length) { errors.push(...messages); found = true; break; }
    }
    if (!found) errors.push('Oracle displays an Error banner.');
  }
  return [...new Set(errors)];
}
""")
            for message in messages:
                if message not in errors:
                    errors.append(message)
        return errors

    def _check_oracle_validation(self) -> None:
        errors = self._oracle_validation_errors()
        if errors:
            raise RuntimeError("; ".join(errors))

    def click_text_in_any_frame(self, text: str, timeout_ms: int = 12000) -> bool:
        if not self.browser_page:
            return False
        for frame in self.browser_page.frames:
            try:
                role_button = frame.get_by_role("button", name=re.compile(text, re.IGNORECASE))
                if role_button.count() > 0:
                    role_button.first.click(timeout=timeout_ms)
                    return True
                role_link = frame.get_by_role("link", name=re.compile(text, re.IGNORECASE))
                if role_link.count() > 0:
                    role_link.first.click(timeout=timeout_ms)
                    return True
                text_locator = frame.get_by_text(text, exact=False)
                if text_locator.count() > 0:
                    text_locator.first.click(timeout=timeout_ms)
                    return True
            except Exception:
                continue
        return False

    def _frames_preferred_first(self, preferred: Frame | None) -> list[Frame]:
        if not self.browser_page:
            return []
        frames = list(self.browser_page.frames)
        if preferred is None:
            return frames
        try:
            idx = frames.index(preferred)
            return [frames[idx]] + frames[:idx] + frames[idx + 1:]
        except ValueError:
            return frames

    # ------------------------------------------------------------------
    # Oracle navigation helpers
    # ------------------------------------------------------------------

    def _oracle_expand_navigator_row_for_label(self, label_substring: str) -> bool:
        if not self.browser_page:
            return False
        js = """
(needle) => {
  const nl = needle.toLowerCase();
  const rows = Array.from(document.querySelectorAll('tr'));
  for (const tr of rows) {
    const t = (tr.innerText || '').toLowerCase();
    if (!t.includes(nl)) continue;
    const tds = tr.querySelectorAll('td');
    if (!tds.length) continue;
    const first = tds[0];
    const imgs = first.querySelectorAll('img');
    for (const img of imgs) {
      const alt = ((img.getAttribute('alt') || '') + (img.getAttribute('title') || '')).toLowerCase();
      const src = (img.getAttribute('src') || '').toLowerCase();
      if (src.includes('disclose') || src.includes('expand') || alt.includes('expand') || alt.includes('disclose')) {
        img.click();
        return true;
      }
    }
    const a = first.querySelector('a');
    if (a) { a.click(); return true; }
    for (const img of tr.querySelectorAll('img')) {
      const src = (img.getAttribute('src') || '').toLowerCase();
      if (src.includes('disclose') || src.includes('expand') || src.includes('folder') || src.includes('menu')) {
        img.click();
        return true;
      }
    }
  }
  return false;
}
"""
        for frame in self.browser_page.frames:
            try:
                if frame.evaluate(js, label_substring):
                    return True
            except Exception:
                continue
        return False

    def _oracle_expand_nic_iexpenses_menu(self) -> None:
        if not self.browser_page:
            return
        nav_label = self._nav_menu_label
        if self._body_contains_text("Create Expense Report"):
            return
        self._oracle_expand_navigator_row_for_label(nav_label)
        self.browser_page.wait_for_timeout(900)
        if self._body_contains_text("Create Expense Report"):
            return
        self.click_text_in_any_frame(nav_label)
        self.browser_page.wait_for_timeout(1000)
        if self._body_contains_text("Create Expense Report"):
            return
        self._oracle_expand_navigator_row_for_label(nav_label)
        self.browser_page.wait_for_timeout(700)

    # ------------------------------------------------------------------
    # Step 1 — General Information
    # ------------------------------------------------------------------

    def wait_for_step1_general_information_ready(self, timeout_ms: int = 120000) -> None:
        if not self.browser_page:
            raise RuntimeError("Browser page not available.")
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            for frame in self.browser_page.frames:
                try:
                    blob = frame.evaluate(
                        "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                    )
                    if not blob:
                        continue
                    if not _blob_shows_wizard_step(blob, 1):
                        continue
                    if "Purpose" not in blob and "purpose" not in blob.lower():
                        continue
                    self.browser_page.wait_for_load_state("domcontentloaded", timeout=5000)
                    self.browser_page.wait_for_timeout(400)
                    return
                except Exception:
                    continue
            self.browser_page.wait_for_timeout(250)
        raise RuntimeError("Timeout waiting for General Information (Step 1) to load.")

    def select_travel_template_in_any_frame(self) -> bool:
        if not self.browser_page:
            return False
        js = """
() => {
  const selects = Array.from(document.querySelectorAll('select'));
  const score = (el) => {
    const txt = ((el.id || '') + ' ' + (el.name || '') + ' ' +
      (el.getAttribute('aria-label') || '') + ' ' +
      (el.closest('tr')?.innerText || '')).toLowerCase();
    return txt.includes('template') || txt.includes('expense type') || txt.includes('type');
  };
  const candidates = selects.filter(score);
  const targetSelect = candidates[0] || selects[0];
  if (!targetSelect) return false;
  const option = Array.from(targetSelect.options).find(o =>
    (o.textContent || '').toLowerCase().includes('travel')
  );
  if (!option) return false;
  targetSelect.value = option.value;
  targetSelect.dispatchEvent(new Event('change', { bubbles: true }));
  targetSelect.dispatchEvent(new Event('input', { bubbles: true }));
  return true;
}
"""
        for frame in self.browser_page.frames:
            try:
                if frame.evaluate(js):
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _purpose_field_locators(frame: Frame) -> tuple[Locator, Locator]:
        return (
            frame.get_by_label(re.compile("purpose", re.IGNORECASE)),
            frame.locator(
                "input[name*='purpose' i], input[id*='purpose' i], "
                "textarea[name*='purpose' i], textarea[id*='purpose' i]"
            ),
        )

    def fill_purpose_in_any_frame(self, value: str) -> bool:
        if not self.browser_page:
            return False
        wanted = re.sub(r"\s+", " ", str(value or "").strip()).lower()
        for frame in self.browser_page.frames:
            try:
                for locator in self._purpose_field_locators(frame):
                    if locator.count() > 0:
                        target = locator.first
                        target.click(timeout=5000)
                        current = ""
                        try:
                            current = target.input_value(timeout=1200) or ""
                        except Exception:
                            current = target.text_content(timeout=1200) or ""
                        have = re.sub(r"\s+", " ", str(current).strip()).lower()
                        if wanted and have == wanted:
                            return True
                        target.fill(value, timeout=5000)
                        target.dispatch_event("input")
                        target.dispatch_event("change")
                        target.press("Tab")
                        self.browser_page.wait_for_timeout(600)

                        # Verify value committed; Oracle ADF PPR can clear it
                        try:
                            verify = target.input_value(timeout=1200) or ""
                        except Exception:
                            verify = ""
                        if not verify.strip():
                            target.click(timeout=5000)
                            target.press_sequentially(
                                value, delay=30, timeout=10000
                            )
                            target.press("Tab")
                            self.browser_page.wait_for_timeout(600)
                            verify = target.input_value(timeout=1200)
                        if re.sub(r"\s+", " ", verify.strip()).lower() == wanted:
                            return True
            except Exception:
                continue
        return False

    _APPROVER_DOM_MARK = "data-rpa-approver-target"

    def _mark_approver_field_via_dom(self, frame: Frame) -> bool:
        try:
            return bool(
                frame.evaluate(
                    f"""
() => {{
  const MARK = "{self._APPROVER_DOM_MARK}";
  const allRoots = [];
  function walk(root) {{
    allRoots.push(root);
    const tree = root.querySelectorAll("*");
    for (let i = 0; i < tree.length; i++) {{
      const el = tree[i];
      if (el.shadowRoot) walk(el.shadowRoot);
    }}
  }}
  walk(document);
  for (let r = 0; r < allRoots.length; r++) {{
    allRoots[r].querySelectorAll("[" + MARK + "]").forEach((e) => e.removeAttribute(MARK));
  }}
  const visible = (el) => {{
    const s = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return s.visibility !== "hidden" && s.display !== "none" && rect.width >= 2 && rect.height >= 2;
  }};
  const isOkInput = (inp) => {{
    if (inp.getAttribute && inp.getAttribute("contenteditable") === "true") return true;
    const tag = inp.tagName;
    if (tag === "TEXTAREA") return true;
    if (tag !== "INPUT") return false;
    const t = (inp.type || "text").toLowerCase();
    return !["hidden","submit","button","checkbox","radio","file","image"].includes(t);
  }};
  function findInRoot(root) {{
    const titled = root.querySelectorAll("input[title], textarea[title]");
    for (let q = 0; q < titled.length; q++) {{
      const inp = titled[q];
      const tit = (inp.getAttribute("title") || "").toLowerCase();
      if (tit.includes("approver") && isOkInput(inp) && visible(inp)) return inp;
    }}
    const cells = "td, th, span, label, div, li";
    const nodes = root.querySelectorAll(cells);
    for (let i = 0; i < nodes.length; i++) {{
      const el = nodes[i];
      if (!visible(el)) continue;
      const t = (el.textContent || "").trim().replace(/\\s+/g, " ");
      if (t.length > 72) continue;
      if (!/^Approver\\b/i.test(t)) continue;
      const row = el.closest("tr");
      if (row && visible(row)) {{
        const tds = Array.from(row.querySelectorAll("td, th"));
        const idx = tds.findIndex((c) => c.contains(el));
        if (idx >= 0) {{
          for (let j = idx + 1; j < tds.length; j++) {{
            const inps = tds[j].querySelectorAll("input, textarea");
            for (let k = 0; k < inps.length; k++) {{
              const inp = inps[k];
              if (isOkInput(inp) && visible(inp)) return inp;
            }}
          }}
        }}
        const inRow = Array.from(row.querySelectorAll("input, textarea")).filter(
          (inp) => isOkInput(inp) && visible(inp)
        );
        if (inRow.length === 1) return inRow[0];
      }}
      let sib = el.nextElementSibling;
      for (let d = 0; d < 6 && sib; d++, sib = sib.nextElementSibling) {{
        if (sib.tagName === "INPUT" || sib.tagName === "TEXTAREA") {{
          if (isOkInput(sib) && visible(sib)) return sib;
        }}
        const inner = sib.querySelector && sib.querySelector("input, textarea");
        if (inner && isOkInput(inner) && visible(inner)) return inner;
      }}
    }}
    return null;
  }}
  for (let i = 0; i < allRoots.length; i++) {{
    const found = findInRoot(allRoots[i]);
    if (found) {{
      found.setAttribute(MARK, "1");
      return true;
    }}
  }}
  return false;
}}
"""
                )
            )
        except Exception:
            return False

    def fill_approver_in_any_frame(self, value: str, *, accept_browser_value: bool = False) -> bool:
        self._approver_search_cleared = False
        if not self.browser_page:
            return False
        approver_name = re.compile(r"approver", re.IGNORECASE)
        mark_sel = f'[{self._APPROVER_DOM_MARK}="1"]'
        name_pat = re.compile(r"\s+".join(map(re.escape, value.split())), re.IGNORECASE)

        def run_approver_interaction(fr: Frame, target: Any) -> bool:
            try:
                current = ""
                try:
                    current = target.input_value(timeout=1200) or ""
                except Exception:
                    current = target.text_content(timeout=1200) or ""
                if name_pat.fullmatch(current.strip()):
                    return True
                if accept_browser_value and current.strip():
                    self.set_status("Keeping the approver entered in Chromium; Oracle will validate it on Save.")
                    return True
                target.click(timeout=4000)
                try:
                    target.fill("", timeout=3500)
                except Exception:
                    target.press("ControlOrMeta+a")
                    target.press("Backspace")
                try:
                    target.fill(value, timeout=3500)
                except Exception:
                    target.press_sequentially(value, delay=12, timeout=8000)
                assert self.browser_page is not None
                self.browser_page.wait_for_timeout(280)

                selected_from_dropdown = False
                popup_roots = fr.locator(
                    '[role="listbox"], [role="tree"], [role="grid"], '
                    '[class*="popup" i], [class*="Popup" i], [class*="lov" i]'
                )
                try:
                    nroots = popup_roots.count()
                    for ri in range(min(nroots, 6)):
                        root = popup_roots.nth(ri)
                        if not root.is_visible(timeout=400):
                            continue
                        for opt in (
                            root.get_by_role("option", name=name_pat),
                            root.get_by_role("row", name=name_pat),
                        ):
                            try:
                                if opt.count() > 0:
                                    opt.first.click(timeout=3500)
                                    selected_from_dropdown = True
                                    break
                            except Exception:
                                continue
                        if selected_from_dropdown:
                            break
                except Exception:
                    pass

                if not selected_from_dropdown:
                    for suggestion in (
                        fr.get_by_role("option", name=name_pat),
                        fr.get_by_role("row", name=name_pat),
                    ):
                        try:
                            if suggestion.count() > 0 and suggestion.first.is_visible(timeout=800):
                                suggestion.first.click(timeout=3500)
                                selected_from_dropdown = True
                                break
                        except Exception:
                            continue

                if selected_from_dropdown:
                    self.browser_page.wait_for_timeout(500)
                    if name_pat.fullmatch(target.input_value(timeout=1200).strip()):
                        return True
                # Do not leave unconfirmed search text for another candidate to accept as a value.
                target.fill("", timeout=3500)
                self._approver_search_cleared = True
                return False
            except Exception:
                return False

        def approver_locator_candidates(fr: Frame):
            yield fr.get_by_label(approver_name)
            yield fr.get_by_role("combobox", name=approver_name)
            yield fr.get_by_role("searchbox", name=approver_name)
            yield fr.get_by_role("textbox", name=approver_name)
            yield fr.locator(
                "input[aria-label*='approver' i], input[placeholder*='approver' i], "
                "[role='combobox'][aria-label*='approver' i]"
            )
            yield fr.locator(
                "input[name*='approver' i], input[id*='approver' i], "
                "input[name*='manager' i], input[id*='manager' i]"
            )
            yield fr.locator("tr").filter(
                has_text=re.compile(r"\bApprover\b", re.IGNORECASE)
            ).locator("input, [role='textbox'], [role='combobox'], [contenteditable='true']")

        def clear_marks_in_frame(fr: Frame) -> None:
            try:
                fr.evaluate(
                    f"""
() => {{
  const MARK = "{self._APPROVER_DOM_MARK}";
  function clearUnder(root) {{
    root.querySelectorAll("[" + MARK + "]").forEach((e) => e.removeAttribute(MARK));
    root.querySelectorAll("*").forEach((el) => {{
      if (el.shadowRoot) clearUnder(el.shadowRoot);
    }});
  }}
  clearUnder(document);
}}
"""
                )
            except Exception:
                pass

        assert self.browser_page is not None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            for frame in self.browser_page.frames:
                try:
                    blob = frame.evaluate(
                        "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                    )
                except Exception:
                    continue
                if any(_blob_shows_wizard_step(blob, s) for s in range(2, 7)):
                    continue
                if _frame_inner_text_has_approver_label(blob):
                    for locator in approver_locator_candidates(frame):
                        try:
                            if locator.count() == 0:
                                continue
                            target = locator.first
                            if not target.is_visible(timeout=500):
                                continue
                        except Exception:
                            continue
                        if run_approver_interaction(frame, target):
                            clear_marks_in_frame(frame)
                            return True
                clear_marks_in_frame(frame)
                if self._mark_approver_field_via_dom(frame):
                    try:
                        dom_loc = frame.locator(mark_sel)
                        if dom_loc.count() > 0 and dom_loc.first.is_visible(timeout=1200):
                            if run_approver_interaction(frame, dom_loc.first):
                                clear_marks_in_frame(frame)
                                return True
                    finally:
                        clear_marks_in_frame(frame)
            self.browser_page.wait_for_timeout(220)
        return False

    # ------------------------------------------------------------------
    # Wizard controls (Save / Next / Cancel)
    # ------------------------------------------------------------------

    def click_save_button_wizard_in_any_frame(
        self,
        timeout_ms: int = 20000,
        body_must_contain: str | None = "Step 1 of 6",
        *,
        wizard_step: int | None = None,
        wizard_total: int = 6,
        allow_unscoped: bool = True,
    ) -> bool:
        if not self.browser_page:
            return False

        def frame_context_matches(blob: str) -> bool:
            if wizard_step is not None:
                return _blob_shows_wizard_step(blob, wizard_step, wizard_total)
            if body_must_contain:
                return body_must_contain in blob
            return True

        name_pat = re.compile(r"^\s*Save\s*$", re.IGNORECASE)
        for frame in self.browser_page.frames:
            try:
                blob = frame.evaluate(
                    "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                )
                if not frame_context_matches(blob or ""):
                    continue
                btn = frame.get_by_role("button", name=name_pat)
                if btn.count() > 0:
                    first = btn.first
                    if first.is_enabled():
                        first.click(timeout=timeout_ms)
                        return True
            except Exception:
                continue
        for frame in self.browser_page.frames:
            try:
                blob = frame.evaluate(
                    "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                )
                if not frame_context_matches(blob or ""):
                    continue
                clicked = frame.evaluate("""
() => {
  const inputs = Array.from(document.querySelectorAll("input[type='submit'], input[type='button']"));
  for (const el of inputs) {
    const v = (el.value || '').trim();
    if (!/^save$/i.test(v)) continue;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') continue;
    if (el.disabled) continue;
    el.click();
    return true;
  }
  return false;
}
""")
                if clicked:
                    return True
            except Exception:
                continue
        if allow_unscoped and (body_must_contain or wizard_step is not None):
            return self.click_save_button_wizard_in_any_frame(
                timeout_ms=timeout_ms, body_must_contain=None, wizard_step=None
            )
        return False

    def _try_click_wizard_next_in_frame_dom(self, frame: Frame) -> bool:
        try:
            return bool(
                frame.evaluate("""
() => {
  const norm = (s) => (s || '').replace(/[\\u200b\\u200c\\u200d\\ufeff]/g, '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const visible = (el) => {
    if (!el || el.disabled) return false;
    const st = window.getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return st.visibility !== 'hidden' && st.display !== 'none' && r.width > 2 && r.height > 2;
  };
  const label = (el) => norm(el.textContent || el.value || el.getAttribute('aria-label') || el.getAttribute('title') || '');
  const els = Array.from(document.querySelectorAll('button, input[type="submit"], input[type="button"], a'));
  for (const el of els) { if (label(el) === 'next' && visible(el)) { el.click(); return true; } }
  return false;
}
""")
            )
        except Exception:
            return False

    def wait_for_wizard_next_enabled_and_click(
        self,
        timeout_ms: int = 120000,
        *,
        wizard_step: int | None = None,
        wizard_total: int = 6,
    ) -> bool:
        if not self.browser_page:
            return False

        def frame_context_matches(blob: str) -> bool:
            if wizard_step is not None:
                return _blob_shows_wizard_step(blob, wizard_step, wizard_total)
            return True

        name_pat = re.compile(r"^\s*Next\s*$", re.IGNORECASE)
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            for frame in self.browser_page.frames:
                try:
                    blob = frame.evaluate(
                        "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                    )
                    if not frame_context_matches(blob or ""):
                        continue
                    btn = frame.get_by_role("button", name=name_pat)
                    if btn.count() > 0:
                        first = btn.first
                        if first.is_enabled():
                            first.click(timeout=20000)
                            return True
                    if self._try_click_wizard_next_in_frame_dom(frame):
                        return True
                except Exception:
                    continue
            self.browser_page.wait_for_timeout(300)
        return False

    def click_cancel_button_wizard_in_any_frame(
        self, timeout_ms: int = 20000, *, wizard_step: int | None = None, wizard_total: int = 6
    ) -> bool:
        if not self.browser_page:
            return False

        def frame_context_matches(blob: str) -> bool:
            if wizard_step is not None:
                return _blob_shows_wizard_step(blob, wizard_step, wizard_total)
            return True

        name_pat = re.compile(r"^\s*Cancel\s*$", re.IGNORECASE)
        for frame in self.browser_page.frames:
            try:
                blob = frame.evaluate(
                    "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                )
                if not frame_context_matches(blob or ""):
                    continue
                btn = frame.get_by_role("button", name=name_pat)
                if btn.count() > 0 and btn.first.is_enabled():
                    btn.first.click(timeout=timeout_ms)
                    return True
                link = frame.get_by_role("link", name=name_pat)
                if link.count() > 0 and link.first.is_enabled():
                    link.first.click(timeout=timeout_ms)
                    return True
            except Exception:
                continue
        for frame in self.browser_page.frames:
            try:
                blob = frame.evaluate(
                    "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                )
                if not frame_context_matches(blob or ""):
                    continue
                clicked = frame.evaluate("""
() => {
  const norm = (s) => (s || '').replace(/[\\u200b\\u200c\\u200d\\ufeff]/g, '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const visible = (el) => {
    if (!el || el.disabled) return false;
    const st = window.getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return st.visibility !== 'hidden' && st.display !== 'none' && r.width > 2 && r.height > 2;
  };
  const inputs = Array.from(document.querySelectorAll("input[type='submit'], input[type='button'], button, a"));
  for (const el of inputs) {
    const v = norm(el.value || el.textContent || '');
    if (v !== 'cancel') continue;
    if (!visible(el)) continue;
    el.click();
    return true;
  }
  return false;
}
""")
                if clicked:
                    return True
            except Exception:
                continue
        return False

    _UNSAVED_PROMPT_CLICK_OK_JS = """
() => {
  const visible = (el) => {
    if (!el || el.disabled) return false;
    const st = window.getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return st.visibility !== 'hidden' && st.display !== 'none' && r.width > 2 && r.height > 2;
  };
  const blob = ((document.body && document.body.innerText) || '').toLowerCase();
  if (!blob.includes('have not been saved') && !blob.includes('changes will be discarded')) return false;
  const candidates = Array.from(
    document.querySelectorAll("button, a[href], input[type='button'], input[type='submit'], span[role='button']")
  );
  for (const el of candidates) {
    const raw = (el.textContent || el.value || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
    if (!raw) continue;
    if (!/^ok$/i.test(raw) && !/^yes$/i.test(raw)) continue;
    if (visible(el)) { el.click(); return true; }
  }
  return false;
}
"""

    def _dismiss_unsaved_changes_prompt_in_any_frame(self, timeout_ms: int = 15000) -> bool:
        if not self.browser_page:
            return False
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            for frame in self.browser_page.frames:
                try:
                    if frame.evaluate(self._UNSAVED_PROMPT_CLICK_OK_JS):
                        self.browser_page.wait_for_timeout(400)
                        return True
                except Exception:
                    continue
            self.browser_page.wait_for_timeout(200)
        return False

    # ------------------------------------------------------------------
    # Step 2 — Credit Card Transactions (scraping)
    # ------------------------------------------------------------------

    def wait_for_step2_credit_card_transactions(self, timeout_ms: int = 120000) -> None:
        if not self.browser_page:
            raise RuntimeError("Browser page not available.")
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            for frame in self.browser_page.frames:
                try:
                    blob = frame.evaluate(
                        "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                    )
                    if not blob:
                        continue
                    if _blob_shows_wizard_step(blob, 2):
                        self.browser_page.wait_for_timeout(500)
                        return
                    if not _blob_shows_wizard_step(blob, 1) and "Credit Card Transactions" in blob:
                        self.browser_page.wait_for_timeout(500)
                        return
                except Exception:
                    continue
            self.browser_page.wait_for_timeout(300)
        raise RuntimeError("Timeout waiting for Credit Card Transactions (Step 2) to load.")

    _STEP2_CREDIT_TABLE_SNAPSHOT_JS = r"""
() => {
  const clean = (v) => (v || '').replace(/\s+/g, ' ').trim();
  const norm = (v) => clean(v).toLowerCase();
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return style.visibility !== 'hidden' && style.display !== 'none'
      && rect.width > 2 && rect.height > 2;
  };
  const noCards = /^(?:(?:there are|you have) )?no credit card transactions(?: (?:are )?(?:available(?: for expense reporting)?|found|to display))?\.?$/i;
  const noResults = /^no (?:results|data|records) found\.?$|^no rows to display\.?$/i;
  const creditEmpty = Array.from(document.querySelectorAll('div, span, p, td'))
    .some(el => isVisible(el) && noCards.test(clean(el.innerText)));
  let best = null;
  let bestScore = -1;
  const tables = Array.from(document.querySelectorAll('table'));
  for (const table of tables) {
    const headerRow = table.tHead?.rows[0] || table.rows[0];
    if (!headerRow || !isVisible(table)) continue;
    const headerCells = Array.from(headerRow.cells);
    const ht = headerCells.map((c) => norm(c.textContent || ''));
    const locationCols = {
      city: ht.findIndex(t => /^(?:merchant|vendor) city$/.test(t)),
      region: ht.findIndex(t => /^(?:merchant|vendor) (?:state(?:\s*\/\s*province)?|province|region)$/.test(t)),
      country: ht.findIndex(t => /^(?:merchant|vendor) country$/.test(t)),
      latitude: ht.findIndex(t => /^(?:merchant|vendor) latitude$/.test(t)),
      longitude: ht.findIndex(t => /^(?:merchant|vendor) longitude$/.test(t)),
    };
    const mi = ht.findIndex((t) =>
      !/^(?:merchant|vendor) (?:city|state|province|region|country|latitude|longitude|location|address|postal|zip)\b/.test(t)
      && (t.includes('merchant') || t.includes('vendor') || t.includes('payee') || t.includes('supplier')));
    const di = ht.findIndex((t) =>
      /\bdate\b/.test(t) || t.includes('trans date') || t.includes('transaction date')
      || t.includes('posting date') || t.includes('post date'));
    // Keep the card's billed amount separate from the original purchase.
    const billed = /^(?:card )?(?:billed|billing|statement|settlement) (?:amount|amt|currency|ccy)$/;
    const isAmount = t => /\b(?:amount|amt)\b/.test(t);
    const isCurrency = t => t.includes('currency') || /^curr/.test(t) || /\bccy\b/.test(t);
    const original = ht.findIndex(t => isAmount(t) && !billed.test(t));
    const ai = original >= 0 ? original : ht.findIndex(isAmount);
    const bi = ht.findIndex((t, i) => i !== ai && billed.test(t) && isAmount(t));
    const ci = ht.findIndex(t => isCurrency(t) && (bi < 0 || !billed.test(t)));
    const bc = ht.findIndex(t => billed.test(t) && isCurrency(t));
    if (mi < 0 || di < 0 || ai < 0) continue;
    let score = ci >= 0 ? 1 : 0;
    if (table.querySelector('input[type="checkbox"]')) score += 1;
    if (score > bestScore) { bestScore = score; best = { table, headerRow, mi, di, ci, ai, bi, bc, locationCols }; }
  }
  if (!best) return creditEmpty ? { ok: true, empty: true, rows: [] } : { ok: false };
  const { table, headerRow, mi, di, ci, ai, bi, bc, locationCols } = best;
  const tableRect = table.getBoundingClientRect();
  const visibleArea = Math.round(tableRect.width * tableRect.height);
  let pageRange = null;
  let hasPager = false;
  let container = table;
  let bestPrDist = Infinity;
  for (let depth = 0; depth < 5 && container; depth++, container = container.parentElement) {
    const elems = container.querySelectorAll('span, td, div, select, th, li, a, button, [role="link"]');
    for (const pg of elems) {
      if (!isVisible(pg)) continue;
      const pgText = clean(pg.matches('select') ? pg.selectedOptions[0]?.textContent : pg.innerText);
      const pagerLabel = clean(pg.getAttribute('aria-label') || pg.getAttribute('title')
        || pg.querySelector('img[alt]')?.alt || pgText);
      if (pg.matches('a, button, [role="link"]') && !pg.matches(':disabled, [aria-disabled="true"]')
          && (/^(?:next|previous)\s+(?:\d+|[a-z]+)$/i.test(pagerLabel)
              || (pg.matches('a, [role="link"]') && /^(?:next|previous)$/i.test(pagerLabel)))) {
        hasPager = true;
      }
      if (pgText.length > 50) continue;
      const pm = pgText.match(/^(\d+)\s*[-\u2013\u2014]\s*(\d+)\s+of\s+(\d+)$/i);
      if (!pm) continue;
      const pgr = pg.getBoundingClientRect();
      const dist = Math.abs(pgr.top - tableRect.top) + Math.abs(pgr.left - tableRect.left);
      if (dist < bestPrDist) {
        bestPrDist = dist;
        pageRange = [Number(pm[1]), Number(pm[2]), Number(pm[3])];
      }
    }
    if (pageRange) break;
  }
  const bodyRows = table.tBodies.length
    ? Array.from(table.tBodies[0].querySelectorAll('tr')) : Array.from(table.rows);
  const rows = [];
  let empty = creditEmpty || Boolean(pageRange && pageRange.every(value => value === 0));
  let unreadableRows = 0;
  bodyRows.forEach((tr, rowIndex) => {
    if (tr === headerRow || tr.closest('table') !== table || !isVisible(tr)) return;
    if (noResults.test(clean(tr.innerText))) { empty = true; return; }
    if (tr.cells.length <= 1 && !tr.querySelector('input[type="checkbox"]')) return;
    const field = (idx) => clean(tr.cells[idx]?.innerText);
    const merchant = field(mi), dateStr = field(di), cur = field(ci), amt = field(ai);
    if (!merchant || !dateStr || !amt || (ci >= 0 && !cur)) { unreadableRows++; return; }
    const location = Object.fromEntries(Object.entries(locationCols).map(([key, idx]) => [key, field(idx)]));
    rows.push({
      row_index: rowIndex, merchant_name: merchant, transaction_date: dateStr,
      currency: cur, amount: amt, merchant_location: location,
      billed_amount: field(bi), billed_currency: field(bc),
    });
  });
  return { ok: true, tableIndex: tables.indexOf(table), visibleArea, pageRange, rows, empty, hasPager, unreadableRows };
}
"""

    def _step2_pick_best_credit_snapshot(self) -> tuple[Frame, dict] | None:
        if not self.browser_page:
            return None
        ranked: list[tuple[Frame, dict, int, int]] = []
        for frame in self.browser_page.frames:
            try:
                data = frame.evaluate(self._STEP2_CREDIT_TABLE_SNAPSHOT_JS)
                if not data or not isinstance(data, dict) or not data.get("ok"):
                    continue
                rows = data.get("rows") or []
                pr = data.get("pageRange")
                if not rows and not pr and not data.get("empty") and not data.get("unreadableRows"):
                    continue
                va = int(data.get("visibleArea") or 0)
                ranked.append((frame, data, va, len(rows)))
            except Exception:
                continue
        if not ranked:
            return None
        ranked.sort(key=lambda x: (x[2], x[3]), reverse=True)
        return (ranked[0][0], ranked[0][1])

    def get_step2_credit_table_page_range_in_any_frame(self) -> tuple[int, int, int] | None:
        picked = self._step2_pick_best_credit_snapshot()
        page_range = self._credit_snapshot_page_range(picked[1]) if picked else None
        return page_range or self._get_transactions_page_range_in_any_frame()

    @staticmethod
    def _credit_snapshot_page_range(data: dict) -> tuple[int, int, int] | None:
        pr = data.get("pageRange")
        if pr and isinstance(pr, (list, tuple)) and len(pr) == 3:
            return (int(pr[0]), int(pr[1]), int(pr[2]))
        return None

    def _get_transactions_page_range_in_any_frame(self) -> tuple[int, int, int] | None:
        if not self.browser_page:
            return None
        triples: list[tuple[int, int, int]] = []
        for frame in self.browser_page.frames:
            try:
                text_match = frame.evaluate("""
(expectedVisible) => {
  const txt = document.body?.innerText || '';
  const re = /(\\d+)\\s*-\\s*(\\d+)\\s+of\\s+(\\d+)/gi;
  const triples = [];
  let m;
  while ((m = re.exec(txt)) !== null) { triples.push([Number(m[1]), Number(m[2]), Number(m[3])]); }
  if (!triples.length) return null;
  const pickFrom = (cands) => {
    if (!cands.length) return null;
    const maxTotal = Math.max(...cands.map((t) => t[2]));
    const same = cands.filter((t) => t[2] === maxTotal);
    return same.reduce((a, b) => (b[1] > a[1] ? b : a));
  };
  return pickFrom(triples);
}
""", None)
                if text_match and len(text_match) == 3:
                    triples.append((int(text_match[0]), int(text_match[1]), int(text_match[2])))
            except Exception:
                continue
        if not triples:
            return None
        max_total = max(t[2] for t in triples)
        best = [t for t in triples if t[2] == max_total]
        return max(best, key=lambda t: t[1])

    # ------------------------------------------------------------------
    # Table pagination
    # ------------------------------------------------------------------

    def _click_table_pagination_next_via_dom_in_frame(self, frame: Frame) -> bool:
        js = r"""
() => {
  const words = 'one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty'.split(' ');
  const reNum = /^Next\s+(\d+)/i;
  const reWord = new RegExp('^Next\\s+(' + words.join('|') + ')\\b', 'i');
  const isVis = (el) => {
    const st = window.getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return st.visibility !== 'hidden' && st.display !== 'none' && r.width > 0 && r.height > 0;
  };
  const nodes = Array.from(document.querySelectorAll('a, button, [role="button"], [role="link"]'));
  for (const el of nodes) {
    const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    if (!reNum.test(t) && !reWord.test(t)) continue;
    if (!isVis(el)) continue;
    if (el.disabled) continue;
    el.click();
    return true;
  }
  return false;
}
"""
        try:
            return bool(frame.evaluate(js))
        except Exception:
            return False

    def _click_credit_table_next_near_table(self, frame: Frame) -> bool:
        """Find a pagination 'Next' link near the credit card table in *frame*.

        Walks up from the best-scoring table with merchant/date/amount
        columns, searching each ancestor for a clickable 'Next' element
        (link, button, span, td, etc.)  that is NOT the wizard step-level
        'Next' button.  This avoids accidentally advancing the wizard
        from Step 2 → Step 3.
        """
        js = r"""
() => {
  const clean = (v) => (v || '').replace(/\s+/g, ' ').trim();
  const norm = (v) => clean(v).toLowerCase();
  const isVis = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return st.visibility !== 'hidden' && st.display !== 'none'
      && r.width > 0 && r.height > 0;
  };

  /* ---------- locate the credit-card table ---------- */
  let best = null;
  let bestScore = -1;
  for (const table of document.querySelectorAll('table')) {
    const hdr = table.querySelector('thead tr') || table.querySelector('tr');
    if (!hdr) continue;
    const ht = Array.from(hdr.querySelectorAll('th, td')).map(c => norm(c.textContent || ''));
    let sc = 0;
    if (ht.some(t => t.includes('merchant') || t.includes('vendor') || t.includes('payee'))) sc += 4;
    if (ht.some(t => /\bdate\b/.test(t))) sc += 2;
    if (ht.some(t => /\bamount\b/.test(t) || /\bamt\b/.test(t))) sc += 3;
    if (table.querySelector('input[type="checkbox"]')) sc += 1;
    if (sc > bestScore) { bestScore = sc; best = table; }
  }
  if (!best || bestScore < 4) return false;

  /* ---------- walk up from table, look for 'Next' clickable ---------- */
  const reNextN = /^Next\s+\d+/i;
  const rePlain = /^\s*Next\s*$/i;
  const reStep  = /Step\s+\d+\s+of\s+\d+/i;   /* avoid wizard-level Next */
  let container = best;
  for (let depth = 0; depth < 6 && container; depth++) {
    container = container.parentElement;
    if (!container) break;
    /* If this container includes wizard step text, stop walking up —
       we've gone past the table's pagination area. */
    const containerSnippet = (container.innerText || '').slice(0, 600);
    if (reStep.test(containerSnippet)) break;
    const candidates = Array.from(container.querySelectorAll(
      'a, button, [role="button"], [role="link"]'
    ));
    for (const el of candidates) {
      const t = clean(el.innerText || el.textContent || '');
      /* Only match "Next N" (with a number) to avoid wizard 'Next' */
      if (!reNextN.test(t)) continue;
      if (!isVis(el)) continue;
      if (el.disabled) continue;
      /* Don't click the entire container/page */
      const r = el.getBoundingClientRect();
      if (r.width > 600 || r.height > 200) continue;
      el.click();
      return true;
    }
  }
  return false;
}
"""
        try:
            return bool(frame.evaluate(js))
        except Exception:
            return False

    def _frame_shows_transaction_page_range(self, frame: Frame) -> bool:
        try:
            blob = frame.evaluate(
                "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
            )
            return bool(blob and re.search(r"\d+\s*-\s*\d+\s+of\s+\d+", blob, re.IGNORECASE))
        except Exception:
            return False

    def _click_plain_next_pagination_link(
        self, timeout_ms: int, *, preferred_frame: Frame | None = None
    ) -> bool:
        if not self.browser_page:
            return False
        plain_next = re.compile(r"^\s*Next\s*$", re.IGNORECASE)
        for frame in self._frames_preferred_first(preferred_frame):
            try:
                loc = frame.get_by_role("link", name=plain_next)
                for i in range(loc.count()):
                    candidate = loc.nth(i)
                    try:
                        if candidate.is_visible() and candidate.is_enabled():
                            candidate.click(timeout=timeout_ms)
                            return True
                    except Exception:
                        continue
            except Exception:
                continue
        return False

    def click_expense_table_pagination_next_in_any_frame(
        self,
        timeout_ms: int = 12000,
        *,
        retry_rounds: int = 12,
        pause_between_ms: int = 700,
        preferred_frame: Frame | None = None,
    ) -> bool:
        if not self.browser_page:
            return False
        for attempt in range(retry_rounds):
            # Strategy 0: targeted search near the credit card table —
            # avoids accidentally clicking the wizard-level "Next".
            for frame in self._frames_preferred_first(preferred_frame):
                try:
                    if self._click_credit_table_next_near_table(frame):
                        return True
                except Exception:
                    continue
            # Strategy 1: Playwright role-based search for "Next N"
            for frame in self._frames_preferred_first(preferred_frame):
                try:
                    for role in ("link", "button"):
                        for name_pat in (_EXPENSE_TABLE_NEXT_NAME, _EXPENSE_TABLE_NEXT_NAME_LOOSE):
                            loc = frame.get_by_role(role, name=name_pat)
                            count = loc.count()
                            for i in range(count):
                                candidate = loc.nth(i)
                                try:
                                    if candidate.is_visible() and candidate.is_enabled():
                                        candidate.click(timeout=timeout_ms)
                                        return True
                                except Exception:
                                    continue
                except Exception:
                    continue
            # Strategy 2: plain "Next" link (no number)
            if self._click_plain_next_pagination_link(timeout_ms, preferred_frame=preferred_frame):
                return True
            # Strategy 3: DOM-based "Next N" search
            for frame in self._frames_preferred_first(preferred_frame):
                try:
                    if self._click_table_pagination_next_via_dom_in_frame(frame):
                        return True
                except Exception:
                    continue
            if attempt < retry_rounds - 1:
                self.browser_page.wait_for_timeout(pause_between_ms)
        return False

    def _click_plain_previous_pagination_link(
        self, timeout_ms: int, *, preferred_frame: Frame | None = None
    ) -> bool:
        if not self.browser_page:
            return False
        plain_prev = re.compile(r"^\s*Previous\s*$", re.IGNORECASE)
        for frame in self._frames_preferred_first(preferred_frame):
            try:
                loc = frame.get_by_role("link", name=plain_prev)
                for i in range(loc.count()):
                    candidate = loc.nth(i)
                    try:
                        if candidate.is_visible() and candidate.is_enabled():
                            candidate.click(timeout=timeout_ms)
                            return True
                    except Exception:
                        continue
            except Exception:
                continue
        return False

    def click_expense_table_pagination_previous_in_any_frame(
        self,
        timeout_ms: int = 12000,
        *,
        retry_rounds: int = 8,
        pause_between_ms: int = 700,
        preferred_frame: Frame | None = None,
    ) -> bool:
        if not self.browser_page:
            return False
        for attempt in range(retry_rounds):
            for frame in self._frames_preferred_first(preferred_frame):
                try:
                    for role in ("link", "button"):
                        for name_pat in (_EXPENSE_TABLE_PREV_NAME, _EXPENSE_TABLE_PREV_NAME_LOOSE):
                            loc = frame.get_by_role(role, name=name_pat)
                            for i in range(loc.count()):
                                candidate = loc.nth(i)
                                try:
                                    if candidate.is_visible() and candidate.is_enabled():
                                        candidate.click(timeout=timeout_ms)
                                        return True
                                except Exception:
                                    continue
                except Exception:
                    continue
            if self._click_plain_previous_pagination_link(timeout_ms, preferred_frame=preferred_frame):
                return True
            if attempt < retry_rounds - 1:
                self.browser_page.wait_for_timeout(pause_between_ms)
        return False

    def expense_table_go_to_first_page_in_any_frame(self, *, max_steps: int = 80) -> None:
        if not self.browser_page:
            return
        picked = self._step2_pick_best_credit_snapshot()
        if picked:
            self._step2_credit_card_frame = picked[0]
        for _ in range(max_steps):
            if picked and (page_range := self._credit_snapshot_page_range(picked[1])) and page_range[0] <= 1:
                break
            if not self.click_expense_table_pagination_previous_in_any_frame(
                preferred_frame=self._step2_credit_card_frame,
            ):
                break  # No Previous available — already on first page
            self.browser_page.wait_for_timeout(500)
            picked = self._step2_pick_best_credit_snapshot()
        self.browser_page.wait_for_timeout(350)

    def _has_next_n_pagination_link(
        self, *, preferred_frame: Frame | None = None
    ) -> bool:
        """True when a visible 'Next N' pagination link exists.

        Only matches links like 'Next 10', never plain 'Next' —
        safe to use on the last page without risking the wizard-level
        Next button.
        """
        if not self.browser_page:
            return False
        for frame in self._frames_preferred_first(preferred_frame):
            try:
                for role in ("link", "button"):
                    for name_pat in (_EXPENSE_TABLE_NEXT_NAME, _EXPENSE_TABLE_NEXT_NAME_LOOSE):
                        loc = frame.get_by_role(role, name=name_pat)
                        for i in range(loc.count()):
                            try:
                                if loc.nth(i).is_visible():
                                    return True
                            except Exception:
                                continue
            except Exception:
                continue
        return False

    def _credit_card_table_pagination_can_advance(
        self, *, preferred_frame: Frame | None = None
    ) -> bool:
        if not self.browser_page:
            return False
        for frame in self._frames_preferred_first(preferred_frame):
            try:
                for role in ("link", "button"):
                    for name_pat in (_EXPENSE_TABLE_NEXT_NAME, _EXPENSE_TABLE_NEXT_NAME_LOOSE):
                        loc = frame.get_by_role(role, name=name_pat)
                        for i in range(loc.count()):
                            cand = loc.nth(i)
                            try:
                                if cand.is_visible() and cand.is_enabled():
                                    return True
                            except Exception:
                                continue
            except Exception:
                continue
        for frame in self._frames_preferred_first(preferred_frame):
            if not self._frame_shows_transaction_page_range(frame):
                continue
            plain_next = re.compile(r"^\s*Next\s*$", re.IGNORECASE)
            try:
                loc = frame.get_by_role("link", name=plain_next)
                for i in range(loc.count()):
                    cand = loc.nth(i)
                    try:
                        if cand.is_visible() and cand.is_enabled():
                            return True
                    except Exception:
                        continue
            except Exception:
                continue
        return False

    # ------------------------------------------------------------------
    # Row ingestion
    # ------------------------------------------------------------------

    @staticmethod
    def _scraped_credit_row(raw: dict, page_idx: int) -> dict[str, Any]:
        row: dict[str, Any] = {
            "merchant_name": raw["merchant_name"],
            "transaction_date": raw["transaction_date"],
            "currency": normalize_currency_code(raw["currency"]),
            "amount": raw["amount"],
            "page_index": page_idx,
            "row_index": int(raw["row_index"]),
        }
        if location := merchant_location(raw.get("merchant_location")):
            row["merchant_location"] = location
        if raw.get("billed_amount"):
            row["billed_amount"] = raw["billed_amount"]
            row["billed_currency"] = normalize_currency_code(raw.get("billed_currency"))
        return row

    # ------------------------------------------------------------------
    # Complete Step 2 scrape (paginated)
    # ------------------------------------------------------------------

    def _scrape_credit_card_transactions(
        self, *, on_page: Callable[[Frame, dict], None] | None = None,
    ) -> None:
        """Walk verified pages. Submission may act on each page after it passes the read checks."""
        self._scraped_expense_lines = []
        self._step2_credit_card_frame = None
        max_pages = 150
        self.set_status("Step 2: moving to first page of credit card transactions…")

        def go_to_first_page() -> None:
            self.wait_for_step2_credit_card_transactions()
            self.expense_table_go_to_first_page_in_any_frame()
            self._wait_for_oracle_page_stable(settle_ms=500)

        self._oracle_checkpoint("Transactions: first page", go_to_first_page)

        def scrape_page(page_idx: int, previous_range: tuple[int, int, int] | None) -> tuple[Frame, dict]:
            page = self.browser_page
            if page is None or page.is_closed():
                raise RuntimeError("Open the credit card transactions table in Chromium before retrying.")
            locate = self._step2_pick_best_credit_snapshot()
            if not locate:
                raise RuntimeError("Could not find the credit card transactions table.")
            credit_frame, snap = locate
            self._step2_credit_card_frame = credit_frame

            page_range = self._credit_snapshot_page_range(snap)
            scraped = list(snap.get("rows") or [])
            if snap.get("unreadableRows"):
                raise RuntimeError("Could not read every credit-card transaction on this page.")
            if snap.get("empty"):
                if page_idx or scraped or snap.get("hasPager") or page_range not in (None, (0, 0, 0)):
                    raise RuntimeError("Oracle showed conflicting results for an empty transaction table.")
                self._check_oracle_validation()
                return credit_frame, snap
            if not scraped:
                raise RuntimeError("Oracle did not confirm that the credit-card transaction table was empty.")

            if page_range:
                start, end, total = page_range
                if (
                    start != len(self._scraped_expense_lines) + 1
                    or not start <= end <= total
                    or len(scraped) != end - start + 1
                    or (previous_range and total != previous_range[2])
                ):
                    raise RuntimeError(
                        "Could not verify the transaction page range or row count. "
                        "Return to the expected page in Chromium and retry."
                    )
                self.set_status(f"Reading credit card transactions {start}-{end} of {total}...")
            else:
                if page_idx or snap.get("hasPager"):
                    raise RuntimeError("Could not verify Oracle's pagination for the credit-card transactions.")
                self.set_status("Reading transactions on current page…")

            lines = [self._scraped_credit_row(raw, page_idx) for raw in scraped]
            self._check_oracle_validation()
            self.set_status(f"Read {len(lines)} transaction(s) from page {page_idx + 1}.")
            self._scraped_expense_lines.extend(lines)
            return credit_frame, snap

        def page_advanced(previous_range: tuple[int, int, int]) -> bool:
            current = self.get_step2_credit_table_page_range_in_any_frame()
            return bool(current and current[0] > previous_range[0])

        def advance_page(previous_range: tuple[int, int, int]) -> None:
            page = self.browser_page
            if page is None or page.is_closed():
                raise RuntimeError("The Oracle transaction table is no longer open.")
            if page_advanced(previous_range):
                return

            self.set_status("Moving to next page of transactions (table pagination)...")
            if self.click_expense_table_pagination_next_in_any_frame(
                preferred_frame=self._step2_credit_card_frame,
            ):
                self._wait_for_oracle_page_stable(settle_ms=600)
            if not page_advanced(previous_range):
                raise RuntimeError(
                    "Oracle did not advance to the next transaction page. "
                    "Open the next page in Chromium and retry."
                )

        previous_range = None
        for page_idx in range(max_pages):
            frame, snapshot = self._oracle_checkpoint(
                f"Transactions: read page {page_idx + 1}", lambda: scrape_page(page_idx, previous_range),
            )
            if not self._scraped_expense_lines:
                return
            previous_range = self._credit_snapshot_page_range(snapshot)
            if on_page:
                on_page(frame, snapshot)
            if previous_range is None or previous_range[1] == previous_range[2]:
                return
            if page_idx + 1 == max_pages:
                raise RuntimeError(f"Oracle has more than {max_pages} transaction pages; the scrape is incomplete.")
            self._oracle_checkpoint(
                f"Transactions: advance from page {page_idx + 1}",
                lambda page_range=previous_range: advance_page(page_range),
            )

    def _scrape_wizard_step(self) -> int | None:
        # A transaction pager such as "1 - 2 of 6" is not a wizard step.
        if self.browser_page:
            for frame in self.browser_page.frames:
                try:
                    text = frame.evaluate("() => document.body?.innerText || ''")
                except PlaywrightError:
                    continue
                match = re.search(r"\bStep\s*([1-6])\s*of\s*[56]\b", text, re.I)
                if match:
                    return int(match[1])
        return None

    def _advance_unsaved_scrape(self) -> None:
        """Only the submission workflow saves a report. Never fall back to Save here."""
        if self._scrape_wizard_step() != 2:
            self.set_status("Opening card transactions without saving…")
            if not self.wait_for_wizard_next_enabled_and_click(45_000, wizard_step=1):
                self._check_oracle_validation()
                raise RuntimeError("Oracle did not allow an unsaved scrape. No report was saved by the app.")
            self._wait_for_oracle_page_stable()
            self._check_oracle_validation()
        self.wait_for_step2_credit_card_transactions(timeout_ms=20_000)
        if self._scrape_wizard_step() != 2:
            raise RuntimeError("Could not verify the unsaved card transaction page.")

    def _cancel_scrape_wizard(self) -> None:
        """Discard only a scrape opened by this run, including on early cancellation."""
        page = self.browser_page
        if not page or page.is_closed():
            raise RuntimeError("The scrape window closed before cancellation could be verified.")
        step = self._scrape_wizard_step()
        if step not in (1, 2):
            if step is None and self._body_contains_text("Create Expense Report"):
                return
            raise RuntimeError("Could not verify the Scrape wizard. Check the Oracle window.")

        def on_dialog(dialog: Any) -> None:
            if re.search(r"unsaved|not been saved|discard|cancel|lose .*changes", dialog.message, re.I):
                dialog.accept()
            else:
                dialog.dismiss()

        page.on("dialog", on_dialog)
        self.set_status("Cancelling the unsaved Scrape wizard…")
        try:
            if not self.click_cancel_button_wizard_in_any_frame(wizard_step=step, timeout_ms=5000):
                raise RuntimeError("Could not close the Scrape wizard. Cancel it in Chromium.")
            self._wait_for_oracle_page_stable(settle_ms=400)
            if self._scrape_wizard_step() or not self._body_contains_text("Create Expense Report"):
                self._dismiss_unsaved_changes_prompt_in_any_frame(timeout_ms=3000)
                self._wait_for_oracle_page_stable(settle_ms=400)
            if (self._scrape_wizard_step()
                    or not self._body_contains_text("Create Expense Report")):
                raise RuntimeError("Could not verify cancellation. Check Expenses Home before retrying.")
        finally:
            page.remove_listener("dialog", on_dialog)

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def scrape(
        self,
        portal_url: str,
        approver: str,
        *,
        keep_browser_on_error: bool = True,
    ) -> tuple[list[dict[str, Any]], str]:
        """Full scraping flow: launch browser, sign in, navigate, scrape, cancel, close.

        Returns the complete transaction list and its verified Oracle scope.
        When *keep_browser_on_error* is True (default), Chromium stays open on
        failure so the user can inspect the Oracle page state.
        """
        succeeded = False
        cancelled = False
        opened_scrape = False
        approver = re.sub(r"\s+", " ", str(approver or "").strip())
        if not approver:
            raise RuntimeError("Approver display name is required (set it in Settings).")

        try:
            self._open_oracle_browser(portal_url)

            self._oracle_checkpoint("Oracle sign-in", lambda: self.wait_for_oracle_login(portal_url))
            assert self.browser_page is not None
            self.browser_page.wait_for_timeout(500)

            self.set_status("[AUTOMATING] Expanding iExpenses in Navigator…")
            self._oracle_checkpoint("Open iExpenses", self._oracle_expand_nic_iexpenses_menu)
            scope = self._oracle_checkpoint("Verify Oracle account", lambda: self._oracle_scrape_scope(portal_url))

            def open_report() -> None:
                nonlocal opened_scrape
                if self._scrape_wizard_step():
                    raise RuntimeError("Return to Expenses Home before opening a new Scrape wizard.")
                self.set_status("Opening Create Expense Report…")
                if not self._body_contains_text("Create Expense Report"):
                    self._oracle_expand_nic_iexpenses_menu()
                if not self.click_text_in_any_frame("Create Expense Report"):
                    raise RuntimeError("Could not open 'Create Expense Report'.")
                opened_scrape = True

            self._oracle_checkpoint("Open expense wizard", open_report)

            def fill_general_information() -> None:
                if self._scrape_wizard_step() == 2:
                    return
                self.wait_for_step1_general_information_ready()
                self.set_status("Selecting Travel template…")
                if not self.select_travel_template_in_any_frame():
                    raise RuntimeError("Could not find template dropdown or Travel option.")
                if not self.fill_purpose_in_any_frame("Scrape"):
                    raise RuntimeError("Could not locate Purpose field.")

            self._oracle_checkpoint("General Information: template and purpose", fill_general_information)
            self._set_oracle_approver(approver)
            self._oracle_checkpoint("General Information: continue without saving", self._advance_unsaved_scrape)

            self._scrape_credit_card_transactions()

            self._oracle_checkpoint("Close scrape wizard", self._cancel_scrape_wizard)
            opened_scrape = False

            if self._oracle_scrape_scope(portal_url) != scope:
                raise RuntimeError("The Oracle account changed during the scrape. Start a fresh scrape.")
            succeeded = True
            return self._scraped_expense_lines, scope
        except OracleOperationCancelled:
            cancelled = True
            raise
        finally:
            if opened_scrape:
                # A cancellation request prevents normal checkpoints from running.
                # Attempt cleanup directly without replacing the original error.
                try:
                    self._cancel_scrape_wizard()
                except Exception as exc:
                    self.set_status(f"REVIEW REQUIRED: Check Oracle for an unfinished Scrape report. {exc}")
            if succeeded or cancelled or not keep_browser_on_error:
                self.close_browser()
            else:
                # Detach Playwright but leave the Chromium process running so
                # the user can inspect the page that caused the failure.
                self.set_status(
                    "Scrape failed — Chromium left open for inspection. "
                    "Close it manually when done."
                )
                self._detach_playwright()

    def _save_and_advance_step1(self, timeout_ms: int = 45_000) -> None:
        if self._wizard_any_frame_on_step(2):
            return
        self._wait_for_oracle_page_stable(settle_ms=600)
        self.set_status("Saving General Information…")
        if not self.click_save_button_wizard_in_any_frame():
            self._wait_for_oracle_page_stable(timeout_s=8.0)
            if not self.click_save_button_wizard_in_any_frame():
                raise RuntimeError("Could not click Save on General Information.")
        self._wait_for_oracle_page_stable()
        self.set_status("Clicking Next to Step 2…")
        if not self.wait_for_wizard_next_enabled_and_click(timeout_ms, wizard_step=1):
            self._check_oracle_validation()
            raise RuntimeError("Could not advance from General Information. Review Oracle's validation messages.")
        self._wait_for_oracle_page_stable()
        self._check_oracle_validation()
        self.wait_for_step2_credit_card_transactions(timeout_ms=20_000)
