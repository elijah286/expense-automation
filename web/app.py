"""
Expense Automator — Modern Web UI (NiceGUI).

Run:  python3 -m web.app
macOS `.app`: embedded pywebview window (see `web/macos_single_process_webview.py`). From source, the default is usually the system browser unless `EXPENSE_AUTOMATOR_EMBEDDED=1`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
import threading
import urllib.parse
import webbrowser
from collections import Counter
from concurrent.futures import Future, TimeoutError as FutureTimeout
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from html import escape
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Protocol

from nicegui import app, events, run, ui
from PIL import Image

import keychain_credentials
import local_qwen
from browser.reliability import CardSelectionReview, OracleDraftNotVerified, OracleDraftReview, OracleOperationCancelled
from browser.runtime import BrowserWindow, BrowserWindowBounds
from local_qwen import LOCAL_WARNING_PREFIX, LocalScanCancelled, local_resource_message, retry_notice
from matching.location import merchant_place
from persistence.atomic_json import atomic_write_json, load_json_or_quarantine
from receipt_ai import ReceiptAIConfig, ReceiptMode, english_translation, receipt_scan_conflicts
from receipt_html import HTML_RECEIPT_EXTENSIONS, RECEIPT_DOCUMENT_EXTENSIONS, HtmlReceiptError, read_html_receipt_text
from matching.receipt_details import MAX_DESCRIPTION_LENGTH
from receipt_previews import IMAGE_THUMBNAIL_RENDERER, PDF_RENDERER, converted_photo, image_thumbnail, pdf_thumbnail
from web import startup
from web.env_paths import user_data_dir
from web.exchange_rates import (
    MatchAmount, ReferenceRatesUnavailable, UsdReferenceRates, format_usd, load_usd_reference_rates, matching_amount,
)
from web.launch_ui import BROWSER_STORAGE, KEYCHAIN_STYLE, LAUNCH_BRAND, LAUNCH_STYLE, view_loading
from web.table_columns import TABLE_COLUMNS_HEAD, Column, column_grid_style, table_columns
from web.usage_reporting import usage_endpoint


def _prefs_path() -> Path:
    return user_data_dir() / "preferences.json"


def _load_prefs() -> dict:
    return load_json_or_quarantine(_prefs_path(), {})


def _save_pref(key: str, value: Any) -> None:
    prefs = _load_prefs()
    prefs[key] = value
    atomic_write_json(_prefs_path(), prefs)


_prefs = _load_prefs()
# macOS can ask again even after consent, for example after an app update.
if sys.platform == "darwin" or not _prefs.get("keychain_consented"):
    keychain_credentials.enable_keychain_access_gate()

from web.service import (
    ESTIMATED_MINUTES_PER_ASSISTED_LINE,
    ESTIMATED_MINUTES_PER_ASSISTED_REPORT,
    UNCATEGORIZED_REPORT_ID,
    DashboardImpact,
    DashboardStats,
    ExpenseReportGroup,
    ExpenseService,
    MatchReviewItem,
    ReceiptAlreadyLinked,
    ReceiptDoc,
    ReportReadiness,
    TransactionRow,
    confidence_level,
    purchase_date_review_message,
)
from web.activity_log import ActivitySummary, LogEntry, ReceiptScanState, activity_log, summarize_activity
from web.manual_expense_ui import manual_expense_screen, report_manual_drafts
from web.history_ui import history_screen
from web.vendor_memory_ui import vendor_memory_settings

svc = ExpenseService()
manual_expenses = svc.manual_expenses


def _is_llm_connection_error(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".upper()
    return "API UNREACHABLE" in text or any(
        kw in text for kw in ("CONNECTION", "SSL", "CERTIFICATE", "TLS", "TIMEOUT", "NETWORK")
    )


def _is_llm_task(task_name: str) -> bool:
    normalized = task_name.lower()
    return any(
        marker in normalized
        for marker in (
            "matching", "scan & match", "receipt analysis", "receipt rescan", "generate description", "expense details",
        )
    )


def _open_llm_connection_dialog(message: str = "") -> None:
    detail = (
        "The app could not connect to the LLM service. This often happens when a "
        "corporate VPN or network filter blocks OpenAI."
    )
    with ui.dialog() as dlg, ui.card().style(
        "min-width:420px;max-width:540px;border-radius:16px;padding:28px"
    ):
        with ui.row().classes("items-start gap-3 w-full"):
            ui.icon("cloud_off").classes("text-3xl text-red-500")
            with ui.column().classes("gap-1").style("flex:1;min-width:0"):
                ui.label("Could not connect to the LLM").classes(
                    "text-lg font-bold text-slate-800"
                )
                ui.label(detail).classes("text-sm text-slate-600 leading-relaxed")
                ui.label("Please disable VPN, then try again.").classes(
                    "text-sm font-semibold text-slate-700 mt-2"
                )
                if message:
                    ui.label(message).classes("text-xs text-slate-400 mt-1")
        with ui.row().classes("items-center justify-end gap-2 w-full mt-6"):
            ui.button("OK", on_click=dlg.close).props("no-caps unelevated color=primary")
    dlg.open()


async def _confirm_vpn(action: str, *, vpn_on: bool = False, details: str = "") -> bool:
    """Ask the user to confirm the VPN state for this run."""
    state = "on" if vpn_on else "off"
    instruction = "Connect to your VPN" if vpn_on else "Disconnect from your VPN"
    title = f"Turn VPN {state}"
    with ui.dialog().props(f'aria-label="{title}"') as dialog, ui.card().classes(
        "w-full max-w-md gap-4 rounded-xl p-6"
    ):
        with ui.row().classes("items-center gap-3"):
            ui.icon("vpn_lock" if vpn_on else "cloud_off").classes(
                "text-2xl text-blue-600"
            ).props("aria-hidden=true")
            ui.label(title).classes("text-lg font-bold").style("color:var(--text-primary)")
        with ui.column().classes("gap-2"):
            ui.label(f"{instruction} before you {action}.").classes("text-sm").style(
                "color:var(--text-body)"
            )
            if details:
                ui.label(details).classes("text-sm").style("color:var(--text-muted)")
        with ui.row().classes("w-full justify-end gap-2 pt-2"):
            ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("flat no-caps")
            ui.button(f"VPN is {state}", on_click=lambda: dialog.submit(True)).props(
                "no-caps unelevated color=primary"
            ).classes("action-btn")
    try:
        return (await dialog) is True
    finally:
        dialog.delete()


_RECEIPT_AI_LABELS: dict[ReceiptMode, str] = {"openai": "OpenAI", "local": "Local Qwen"}
_RECEIPT_AI_SETUP_LINKS: dict[ReceiptMode, str] = {
    "openai": "/settings#receipt-ai-openai", "local": "/settings#receipt-ai-local",
}
_ReceiptAIUse = Literal["scan", "match", "scan-and-match", "description"]


def _receipt_ai_notice(mode: ReceiptMode, *, use: _ReceiptAIUse | None = "scan-and-match") -> None:
    with ui.column().classes("w-full gap-2 text-sm").style("color:var(--text-body)"):
        with ui.row().classes("items-center gap-2 font-semibold"):
            if mode == "openai":
                ui.icon("warning").style("color:var(--badge-medium-color)").props("aria-hidden=true")
                ui.label("Data is sent to OpenAI.")
            else:
                ui.icon("check_circle").style("color:var(--badge-high-color)").props("aria-hidden=true")
                ui.label("Receipt AI stays on this computer.")
        if mode == "local":
            ui.label(
                f"No API key or per-token charges. Setup downloads about {local_qwen.LOCAL_MODEL_DOWNLOAD_GB:.1f} GB "
                "of model weights. Make sure your computer is up to the task: 16 GB RAM recommended (8 GB minimum), "
                "plus 1.7 GB of free storage."
            )
            ui.label(
                "Qwen can use significant CPU or GPU and memory. Scans may take longer on CPU; "
                "other apps may slow down, fans may run, and the battery may drain faster, "
                "especially during large batches."
            )
            return
        ui.label(
            "Runs on OpenAI's servers, so it uses fewer resources on your computer. Speed depends on your "
            "connection and the service. Requires internet and an API key; API charges vary by model and token usage."
        )
        if use is None:
            ui.label(
                "Scans send full images and PDFs, or a PDF made from readable HTML receipt text. "
                "Matching and categorization send extracted details, not files."
            )
        if use in ("scan", "scan-and-match"):
            ui.label(
                "Receipt scans send the full receipt image or PDF to OpenAI. "
                "For HTML receipts, scans send a PDF made from the readable text, not the original HTML file. "
                "OpenAI reads purchase details such as the merchant, date, and amount, and can see "
                "any time, location, or other information printed on the receipt."
            )
        if use == "description":
            ui.label("OpenAI receives the selected transaction and extracted receipt details. The file stays on this device.")
        if use in ("match", "scan-and-match"):
            ui.label(
                "AI matching sends transaction details (merchant, date, amount, and currency) "
                "and extracted fields from a locally shortlisted set of receipts to OpenAI to score "
                "and suggest potential matches. Matching does not send files or their paths."
            )
            ui.label(
                "For a matched receipt, OpenAI uses extracted purchase details and the available Oracle "
                "expense types to suggest a category and a short description when supported by the receipt."
            )
        if use in ("description", "match", "scan-and-match"):
            ui.label("For cash and mileage drafts, descriptions can also use the selected expense type or trip distance, "
                     "but not the saved business purpose.")
        ui.label(
            "Do not send confidential or proprietary company information, details of confidential purchases, "
            "or other sensitive data. Only continue if your organization allows you to share the data with OpenAI."
        ).classes("font-semibold")


async def _receipt_ai_privacy_dialog() -> None:
    with ui.dialog().props('aria-label="Receipt AI data sharing"') as dialog, ui.card().classes(
        "w-full max-w-lg gap-4 rounded-xl p-6"
    ):
        ui.label("Receipt AI data sharing").classes("text-lg font-bold")
        _receipt_ai_notice("openai")
        ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
    try:
        await dialog
    finally:
        if not dialog.is_deleted:
            dialog.delete()


class _ActivityStatus(Protocol):
    def __call__(self, message: str, receipt_path: str | None = None, /) -> None: ...


def _show_local_issue(title: str, messages: list[str]) -> None:
    """Keep local diagnostics visible until acknowledged, including after a partial batch."""
    with ui.dialog().props("persistent") as dialog, ui.card().classes("w-full max-w-lg gap-3 p-6"):
        ui.label(title).classes("text-lg font-bold")
        with ui.column().classes("w-full max-h-72 overflow-auto gap-2"):
            for message in dict.fromkeys(messages):
                ui.label(message).classes("text-sm break-words")
        ui.label("No receipts were sent to OpenAI.").classes("text-sm font-semibold")
        ui.button("Close", on_click=dialog.close).props("no-caps autofocus")
    dialog.on("hide", dialog.delete, args=[])
    dialog.open()


async def _confirm_qwen_setup() -> bool:
    title = "Local model: performance and battery"
    with ui.dialog().props(f'persistent aria-label="{title}"') as dialog, ui.card().classes(
        "w-full max-w-lg gap-4 rounded-xl p-6"
    ):
        ui.label(title).classes("text-lg font-bold").style("color:var(--text-primary)")
        _receipt_ai_notice("local")
        ui.label(
            f"Setup may download up to {local_qwen.LOCAL_MODEL_DOWNLOAD_GB:.1f} GB of model weights. "
            "The test uses a built-in sample, not your receipts. You can cancel setup from the activity banner."
        ).classes("text-sm")
        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("flat no-caps autofocus")
            ui.button("Continue with Qwen", on_click=lambda: dialog.submit(True)).props(
                "no-caps unelevated color=primary"
            ).classes("action-btn")
    try:
        return (await dialog) is True
    finally:
        if not dialog.is_deleted:
            dialog.delete()


def _receipt_ai_setup_issue(ai: ReceiptAIConfig) -> str:
    if ai.mode == "openai":
        return "" if ai.api_key else ai.missing_key_message
    if not local_qwen.local_qwen_supported():
        return "This computer does not support the local Qwen runtime."
    if not local_qwen.local_qwen_installed(svc.app_dir):
        return "Install and test Local Qwen in Settings before using it."
    return ""


@ui.refreshable
def _receipt_ai_run_hint(
    button: ui.button | ui.menu_item, action_label: str,
    set_displayed_default: Callable[[ReceiptMode | None], None], choose: Callable[[], Awaitable[None]],
) -> None:
    preferences = svc.get_receipt_ai_preferences()
    mode = preferences.default_mode
    if preferences.ask_every_time or mode is None or _receipt_ai_setup_issue(svc.get_receipt_ai_config(mode=mode)):
        set_displayed_default(None)
        return
    set_displayed_default(mode)
    with ui.row().classes("items-center gap-1 text-xs").bind_visibility_from(button, "visible"):
        if mode == "openai":
            ui.icon("warning").style("color:var(--badge-medium-color)").props("aria-hidden=true")
            ui.label("Using OpenAI (cloud). Do not send confidential data.")
        else:
            ui.icon("check_circle").style("color:var(--badge-high-color)").props("aria-hidden=true")
            ui.label("Using Local Qwen. Stays on this device.")
        ui.button("Change", on_click=choose).props(
            f'flat dense no-caps size=sm aria-label="Change receipt AI provider for {action_label}"'
        ).bind_enabled_from(button, "enabled")


def _bind_receipt_ai_action(
    button: ui.button | ui.menu_item, action_label: str,
    start: Callable[[ReceiptMode | None], Awaitable[None]],
) -> None:
    displayed_default: ReceiptMode | None = None

    def set_displayed_default(mode: ReceiptMode | None) -> None:
        nonlocal displayed_default
        displayed_default = mode

    async def run_default() -> None:
        await start(displayed_default)

    async def choose() -> None:
        await start(None)

    button.on_click(run_default)
    _receipt_ai_run_hint(button, action_label, set_displayed_default, choose)


async def _confirm_receipt_ai(
    action: str, *, use: _ReceiptAIUse, details: str = "", displayed_default: ReceiptMode | None = None,
) -> ReceiptAIConfig | None:
    preferences = svc.get_receipt_ai_preferences()
    if (
        displayed_default is not None
        and displayed_default == preferences.default_mode
        and not preferences.ask_every_time
    ):
        ai = svc.get_receipt_ai_config(mode=displayed_default)
        if not _receipt_ai_setup_issue(ai):
            return ai

    title = "Choose a receipt AI provider"
    with ui.dialog().props(f'no-backdrop-dismiss aria-label="{title}"') as dialog, ui.card().classes(
        "w-full max-w-lg gap-3 rounded-xl p-6"
    ):
        ui.label(title).classes("text-lg font-bold").style("color:var(--text-primary)")
        provider = ui.toggle(_RECEIPT_AI_LABELS, value=preferences.default_mode).props(
            'no-caps aria-label="Receipt AI provider"'
        )
        if details:
            ui.label(details).classes("text-sm").style("color:var(--text-muted)")

        @ui.refreshable
        def _render_choice(mode: ReceiptMode | None) -> None:
            issue = ""
            if mode is not None:
                issue = _receipt_ai_setup_issue(svc.get_receipt_ai_config(mode=mode))
                using = "with Qwen on this computer" if mode == "local" else "using OpenAI"
                ui.label(f"You're about to {action} {using}.").classes("font-semibold text-sm")
                _receipt_ai_notice(mode, use=use)
                if mode == "openai":
                    ui.label("Disconnect from your VPN before continuing.").classes("text-sm")
                if issue:
                    ui.label(issue).classes("text-sm font-semibold").props("role=status")
                    if mode == "openai" or local_qwen.local_qwen_supported():
                        def open_setup() -> None:
                            dialog.submit(None)
                            ui.navigate.to(_RECEIPT_AI_SETUP_LINKS[mode])

                        ui.button(f"Set up {_RECEIPT_AI_LABELS[mode]} in Settings", on_click=open_setup).props(
                            "flat no-caps color=primary"
                        )
            else:
                ui.label("Select a provider to continue.").classes("text-sm")
            ready = mode is not None and not issue
            remember = ui.checkbox("Do not ask again").props("dense")
            remember.set_enabled(ready)
            ui.label(
                "Makes this provider the default. Turn the prompt back on under Receipt AI in Settings."
            ).classes("text-xs").style("color:var(--text-muted)")

            def _continue() -> None:
                if mode is None or provider.value != mode:
                    ui.notify("Review the selected provider before continuing.", type="warning")
                    return
                ai = svc.get_receipt_ai_config(mode=mode)
                if issue := _receipt_ai_setup_issue(ai):
                    _render_choice.refresh(mode)
                    ui.notify(issue, type="warning")
                    return
                if remember.value:
                    try:
                        warnings = svc.save_settings(receipt_mode=mode, receipt_ai_ask_every_time=False)
                    except OSError as exc:
                        activity_log.emit("warning", f"Could not save the receipt AI preference: {exc}")
                        ui.notify(
                            "Could not save the preference. Uncheck Do not ask again to continue once.", type="negative",
                        )
                        return
                    if warnings:
                        for warning in warnings:
                            ui.notify(warning, type="warning")
                        return
                    _receipt_ai_run_hint.refresh()
                dialog.submit(ai)

            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps autofocus")
                name = "Qwen" if mode == "local" else _RECEIPT_AI_LABELS.get(mode, "") if mode else ""
                ui.button(f"Continue with {name}" if name else "Continue", on_click=_continue).props(
                    "no-caps unelevated color=primary"
                ).classes("action-btn").set_enabled(ready)

        _render_choice(preferences.default_mode)
        provider.on_value_change(lambda e: _render_choice.refresh(e.value if e.value in _RECEIPT_AI_LABELS else None))
    try:
        return await dialog
    finally:
        if not dialog.is_deleted:
            dialog.delete()


def _read_version() -> str:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    try:
        return (base / "VERSION").read_text().strip()
    except FileNotFoundError:
        return "0.0.0"

_VERSION = _read_version()

# ---------------------------------------------------------------------------
# In-app update state
# ---------------------------------------------------------------------------
_update_info: dict[str, Any] | None = None
_update_checked = False
_update_lock = threading.Lock()


def _check_update_background() -> None:
    """Run update check in background. Stores result in _update_info."""
    global _update_info, _update_checked
    from web.updater import check_for_update
    try:
        result = check_for_update(_VERSION)
        with _update_lock:
            _update_info = result
            _update_checked = True
    except Exception:
        with _update_lock:
            _update_checked = True


def _ensure_update_check() -> None:
    """Trigger background update check once per session."""
    with _update_lock:
        if _update_checked:
            return
    threading.Thread(target=_check_update_background, daemon=True).start()


# Background task tracking
_task_lock = threading.Lock()
_running_tasks: dict[str, dict[str, Any]] = {}
_OracleIssue = ActivitySummary | CardSelectionReview | OracleDraftReview
_OracleDecision = bool | str
_oracle_pause: tuple[str, _OracleIssue, Future[_OracleDecision]] | None = None
_documents_mutation_lock = asyncio.Lock()
_RECEIPT_SCAN_TASKS = ("Receipt Analysis", "Receipt Rescan", "Scan & Match")

_STALE_TASK_TIMEOUT_S = 90


def _is_task_running(task_name: str) -> bool:
    """Check if a named background task is currently running."""
    with _task_lock:
        t = _running_tasks.get(task_name)
        return bool(t and t.get("running"))


def _activity_target(page: str, report_id: str = "", **item: str) -> str:
    params = urllib.parse.urlencode({k: v for k, v in {"report": report_id, **item}.items() if v})
    return f"{page}?{params}" if params else page


def _run_background(
    task_name: str, fn, on_done_msg: str, on_done: Callable | None = None, *, oracle: bool = False,
    target: str = "", cancel_event: threading.Event | None = None, browser_window: BrowserWindow | None = None,
) -> threading.Thread | None:
    """Run fn in a background thread, tracking status."""
    if task_name in _RECEIPT_SCAN_TASKS and _documents_mutation_lock.locked():
        ui.notify("Wait for the current document update to finish before scanning receipts.", type="warning")
        return None
    with _task_lock:
        if any(
            task.get("running") and (oracle or task.get("oracle") or cancel_event is not None or task.get("local_model"))
            for task in _running_tasks.values()
        ):
            ui.notify("Finish or cancel the current automation before starting another.", type="warning")
            return
        existing = _running_tasks.get(task_name)
        if existing and existing.get("running"):
            last_activity = existing.get("last_activity", 0)
            if last_activity and (time.time() - last_activity) < _STALE_TASK_TIMEOUT_S:
                ui.notify(f"{task_name} is already running", type="warning")
                return
            activity_log.emit(
                "info",
                f"{task_name} appears stalled \u2014 starting new attempt.",
            )

    status_lines: list[str] = []
    receipt_job = _is_llm_task(task_name)
    client = ui.context.client if on_done or cancel_event is not None or receipt_job else None
    loop = asyncio.get_running_loop() if client is not None else None
    started_at = time.time()
    task = {"running": True, "oracle": oracle, "local_model": cancel_event is not None,
            "status": status_lines, "last_activity": started_at, "browser_window": browser_window}
    log_dir = user_data_dir() / "automation-logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        if cancel_event is None or not (reason := local_resource_message(exc)):
            raise
        _show_local_issue(f"{task_name} could not start", [reason])
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_task = re.sub(r"[^A-Za-z0-9_.-]+", "-", task_name.strip()).strip("-") or "task"
    log_path = log_dir / f"{stamp}-{safe_task}.log"

    def _write_run_log(final_state: str, result: Any | None = None) -> None:
        lines = [
            "Expense Automator run log",
            f"Task: {task_name}",
            f"Started: {datetime.fromtimestamp(started_at).isoformat(timespec='seconds')}",
            f"Finished: {datetime.now().isoformat(timespec='seconds')}",
            f"State: {final_state}",
        ]
        if result is not None:
            lines.append(f"Result: {result}")
        lines.append("")
        lines.extend(status_lines)
        try:
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError as exc:
            # A full disk must not prevent the actual scan error reaching the UI.
            issue = "Could not save the run log. " + (local_resource_message(exc) if cancel_event else "")
            activity_log.emit("warning", issue)
            if cancel_event and final_state == "complete":
                _call_on_ui(_show_local_issue, "Local run log unavailable", [issue])
        else:
            activity_log.emit("info", f"Saved run log: {log_path}")

    local_warnings: list[str] = []

    def _on_status(msg: str, receipt_path: str | None = None) -> None:
        if cancel_event is not None and msg.startswith(LOCAL_WARNING_PREFIX):
            local_warnings.append(msg.removeprefix("REVIEW REQUIRED: "))
        status_lines.append(msg)
        activity_log.emit(
            "warning" if "[CREDENTIALS_REJECTED]" in msg or msg.startswith("REVIEW REQUIRED:") else "info",
            msg,
            receipt_path=receipt_path,
        )
        with _task_lock:
            if _running_tasks.get(task_name) is task:
                task["last_activity"] = time.time()

    def _on_recovery(step: str, exc: Exception) -> bool:
        message = f"{task_name} paused — {step}: {exc}"
        status_lines.append(message)
        issue = summarize_activity("error", str(exc), task_name, oracle_step=step)
        activity_log.emit("error", message, summary=issue)
        if _await_oracle_decision(task_name, issue) is True:
            _on_status(f"Retry requested: {step}")
            return True
        return False

    def _call_on_ui(callback: Callable, *args, **kwargs) -> None:
        if client is None or loop is None:
            return

        def invoke() -> None:
            if client.has_socket_connection:
                with client:
                    callback(*args, **kwargs)

        loop.call_soon_threadsafe(invoke)

    def _worker():
        try:
            if oracle:
                result = fn(on_status=_on_status, on_recovery=_on_recovery)
            else:
                result = fn(on_status=_on_status)
            if activity_log.is_cancel_requested():
                status_lines.append("Stopped by user")
                activity_log.emit("info", f"{task_name} stopped by user")
                _write_run_log("stopped", result)
                if cancel_event is not None:
                    _call_on_ui(ui.notify, "Local model stopped.", type="info")
            else:
                if isinstance(result, dict):
                    if receipt_job and result.get("notice"):
                        _call_on_ui(_notify_receipt_notice, result)
                    if (cancel_event is not None or receipt_job) and result.get("error"):
                        raise RuntimeError(result["error"])
                status_lines.append(f"Done: {result}")
                if local_warnings:
                    activity_log.emit("warning", f"{task_name} finished with local model warnings")
                    _call_on_ui(_show_local_issue, "Check the local scan results", local_warnings)
                else:
                    activity_log.emit("success", f"{task_name} complete")
                _write_run_log("needs review" if local_warnings else "complete", result)
                if on_done and not activity_log.is_cancel_requested():
                    _call_on_ui(on_done, result)
        except (OracleOperationCancelled, LocalScanCancelled):
            status_lines.append("Stopped by user")
            activity_log.emit("info", f"{task_name} cancelled")
            _write_run_log("stopped")
            if cancel_event is not None:
                _call_on_ui(ui.notify, "Local model stopped.", type="info")
        except Exception as exc:
            message = (local_resource_message(exc) or str(exc)) if cancel_event is not None else str(exc)
            status_lines.append(f"Error: {message}")
            failure = f"{task_name} failed: {message}"
            issue = summarize_activity("error", failure, task_name)
            activity_log.emit("error", failure, summary=issue)
            _write_run_log("failed")
            if cancel_event is not None:
                _call_on_ui(_show_local_issue, f"{task_name} stopped", [message, *local_warnings])
            elif isinstance(exc, OracleDraftNotVerified):
                _call_on_ui(ui.notify, f"{issue.headline} {issue.guidance}".strip(), type="negative", timeout=15000)
            elif receipt_job:
                if _is_llm_connection_error(exc):
                    _call_on_ui(_open_llm_connection_dialog, "See Activity for details.")
                else:
                    _call_on_ui(ui.notify, issue.headline, type="negative", timeout=8000)
        finally:
            activity_log.clear_active_task()
            with _task_lock:
                if _running_tasks.get(task_name) is task:
                    task["running"] = False

    with _task_lock:
        _running_tasks[task_name] = task
    worker = threading.Thread(target=_worker, daemon=True)
    activity_log.set_active_task(task_name, target, worker=worker, cancel_event=cancel_event)
    activity_log.emit("step", f"Starting {task_name}\u2026")
    activity_log.emit("info", f"Run log: {log_path}")
    if not oracle:  # Oracle already shows a progress banner and its own startup notice.
        ui.notify(f"Started {task_name}...", type="info")
    worker.start()
    return worker


async def _run_receipt_ai_job(
    task_name: str, action: str, fn: Callable[[ReceiptAIConfig, _ActivityStatus], dict[str, Any]], *,
    use: _ReceiptAIUse, details: str = "", target: str = "", on_started: Callable[[], None] | None = None,
    displayed_default: ReceiptMode | None = None,
) -> None:
    ai = await _confirm_receipt_ai(action, use=use, details=details, displayed_default=displayed_default)
    if not ai:
        return

    def work(on_status: _ActivityStatus) -> dict[str, Any]:
        on_status(f"Receipt AI provider: {_RECEIPT_AI_LABELS[ai.mode]}")
        return fn(ai, on_status)

    worker = _run_background(
        task_name, work, "", target=target, cancel_event=threading.Event() if ai.mode == "local" else None,
    )
    if worker and on_started:
        on_started()


_UNAVAILABLE_RECEIPTS_URL = "/documents?filter=unavailable"


def _notify_receipt_notice(result: dict[str, Any]) -> None:
    if notice := result.get("notice"):
        if result.get("unavailable_receipt_count"):
            ui.notify(
                f'{escape(notice)} <a class="underline font-semibold text-current" '
                f'href="{_UNAVAILABLE_RECEIPTS_URL}">Review and remove unavailable receipts</a>',
                html=True, type="warning", timeout=15000, close_button=True,
            )
        else:
            ui.notify(notice, type="warning", timeout=12000)


async def _start_auto_match(
    *, report_id: str = "", on_started: Callable[[], None] | None = None, line_ids: list[str] | None = None,
    displayed_default: ReceiptMode | None = None, visible_ids: list[str] | None = None,
) -> None:
    """Keep the clicked scope through provider selection and optional document scanning."""
    target_ids = line_ids if line_ids is not None else visible_ids
    if not target_ids:
        ui.notify("No unmatched transactions in this view to check.", type="info")
        return
    target = _activity_target("/matching", report_id, line=line_ids[0] if line_ids and len(line_ids) == 1 else "")
    action = "match receipts"
    details = ""
    if line_ids:
        action = "match this transaction" if len(line_ids) == 1 else "match the selected transactions"
    else:
        count = len(target_ids)
        noun = "transaction" if count == 1 else "transactions"
        details = f"Auto-Match will check {count:,} unmatched {noun} for receipt matches."

    def _run_match(ai: ReceiptAIConfig, on_status: _ActivityStatus) -> dict[str, Any]:
        if line_ids is not None:
            return svc.rescan_lines_for_match(line_ids, on_status=on_status, ai=ai)
        return svc.run_full_matching_pipeline(
            on_status=on_status, ai=ai, report_id=report_id, line_ids=target_ids,
        )

    async def _match():
        await _run_receipt_ai_job(
            "Matching", action, _run_match, use="match", details=details, target=target,
            on_started=on_started, displayed_default=displayed_default,
        )

    receipts = await run.io_bound(svc.get_receipts)
    if receipts is None:
        return
    unscanned = [r for r in receipts if r.scannable and not r.analyzed]
    if not unscanned:
        await _match()
        return

    count = len(unscanned)
    with ui.dialog() as dlg, ui.card().style(
        "min-width:420px;max-width:520px;border-radius:16px;padding:28px"
    ):
        ui.label("Unscanned documents").classes("text-lg font-bold mb-2")
        if details:
            ui.label(details).classes("text-sm").style("color:var(--text-muted)")
        ui.html(
            f"""
            <div style="font-size:0.9rem;line-height:1.55;color:#475569">
              <p style="margin:0 0 12px 0">
                <b>{count} document{'s have' if count != 1 else ' has'}</b> been added but not yet
                scanned. They will not be checked for a match unless scanned first.
              </p>
              <p style="margin:0 0 12px 0">
                Scan those documents first, or match using only previously scanned documents.
              </p>
            </div>
            """
        )
        with ui.row().classes("items-center justify-end gap-2 w-full mt-4"):
            async def _skip():
                dlg.close()
                await _match()

            async def _scan_first():
                dlg.close()
                def _do_scan(ai: ReceiptAIConfig, on_status: _ActivityStatus) -> dict[str, Any]:
                    activity_log.set_waiting_items(target_ids)
                    result = svc.analyze_receipts(on_status=on_status, ai=ai, on_receipt_status=on_status)
                    if result.get("error"):
                        return result
                    if activity_log.is_cancel_requested():
                        return {"cancelled": True}
                    activity_log.set_progress(None, "Matching transactions")
                    return _run_match(ai, on_status)

                await _run_receipt_ai_job(
                    "Scan & Match",
                    "scan and match receipts",
                    _do_scan,
                    use="scan-and-match",
                    details=details,
                    target=target,
                    on_started=on_started,
                    displayed_default=displayed_default,
                )

            ui.button("Cancel", on_click=dlg.close).props("flat no-caps")
            ui.button("Match scanned only", on_click=_skip).props("flat no-caps")
            ui.button("Scan first, then match", on_click=_scan_first).props(
                "no-caps unelevated color=primary"
            ).classes("action-btn")
    dlg.open()


async def _confirm_oracle_vpn(action: str, *, details: str = "") -> bool:
    instructions = "Keep the Oracle browser window open while automation runs."
    if not svc.get_settings()["oracle_login_saved"]:
        instructions = "Sign in to Oracle in the browser window, including any two-factor prompt. " + instructions
    return await _confirm_vpn(action, vpn_on=True, details=f"{instructions} {details}".strip())


_keychain_notice_active = False
_launch_keychain_offered = False


def _offer_launch_keychain() -> bool:
    return (
        sys.platform == "darwin"
        and bool(_prefs.get("keychain_consented"))
        and not _launch_keychain_offered
        and keychain_credentials.is_keychain_access_gated()
    )


async def _show_keychain_secure_storage_dialog(
    *, on_continue: Callable[[], None] | None = None,
) -> bool:
    """Disclose the native prompt before opening the vault. Dismissal never grants access."""
    global _keychain_notice_active
    if _keychain_notice_active:
        return False
    _keychain_notice_active = True
    is_mac = sys.platform == "darwin"
    try:
        with ui.dialog().props(
            'no-backdrop-dismiss aria-labelledby="ea-keychain-title" aria-describedby="ea-keychain-detail"'
        ) as dlg, ui.card().classes("w-full gap-3").style(
            "max-width:30rem;border-radius:16px;padding:clamp(1rem,5vw,1.75rem)"
        ):
            ui.icon("lock_outline", size="sm").classes("text-primary").props("aria-hidden=true")
            ui.html("Allow access to macOS Keychain?" if is_mac else "Enable secure storage?", tag="h2").classes(
                "text-lg font-semibold leading-snug m-0"
            ).props('id="ea-keychain-title"')
            detail = (
                "macOS may ask for your “login” Keychain password (usually the password you use to sign in "
                "to this Mac) before Expense Automator can use your saved Oracle sign-in or AI provider keys."
                if is_mac else
                "Expense Automator uses your system's secure storage for AI provider keys and optional "
                "Oracle sign-in. Your operating system may ask you to grant access."
            )
            ui.label(detail).classes("text-sm leading-relaxed").props('id="ea-keychain-detail"')
            if is_mac:
                ui.label(
                    "Enter your Mac password only in the macOS dialog. Expense Automator never sees it."
                ).classes("text-sm font-semibold leading-relaxed")
            ui.label(
                "Choose Not now to continue without Keychain access. You can unlock it later in Settings."
                if is_mac else "You can enable secure storage later in Settings."
            ).classes("text-sm leading-relaxed")
            with ui.row().classes("items-center justify-end gap-2 w-full mt-2"):
                ui.html("Not now", tag="button").props("type=button").classes("ea-keychain-action").on(
                    "click", lambda: dlg.submit(False),
                )
                ui.html("Continue", tag="button").props("type=button").classes(
                    "ea-keychain-action ea-keychain-continue",
                ).on("click", lambda: dlg.submit(True))

        proceed = await dlg
        if not dlg.is_deleted:
            dlg.delete()
        if not proceed:
            return False
        if on_continue:
            on_continue()
        try:
            warning = await run.io_bound(
                keychain_credentials.grant_keychain_access_after_user_consent, preload_oracle=is_mac,
            )
        except (ImportError, OSError, RuntimeError) as exc:
            activity_log.emit("warning", f"Could not unlock secure storage ({type(exc).__name__}).")
            message = "Could not unlock secure storage. Try again in Settings."
            if on_continue:
                startup.warn(message)
            else:
                ui.notify(message, type="warning", timeout=8000)
            return False
        if warning:
            startup.warn(warning)
        try:
            _save_pref("keychain_consented", True)
        except OSError as exc:
            activity_log.emit("warning", f"Could not save the secure storage preference: {exc}")
            startup.warn("Secure storage was enabled, but the preference could not be saved.")
        return True
    finally:
        _keychain_notice_active = False


async def _enable_secure_storage() -> None:
    if await _show_keychain_secure_storage_dialog():
        ui.navigate.reload()


def _schedule_keychain_consent_if_needed() -> None:
    if sys.platform == "darwin" or not keychain_credentials.is_keychain_access_gated():
        return
    if not svc.credentials_ready():
        return
    settings = svc.get_settings()
    if settings.get("receipt_mode") != "openai" or not settings.get("openai_key_set"):
        return
    async def _show() -> None:
        if keychain_credentials.is_keychain_access_gated():
            await _enable_secure_storage()

    ui.timer(0.05, _show, once=True)


# ---------------------------------------------------------------------------
# Activity panel
# ---------------------------------------------------------------------------

_TERMINAL_HTML = """\
<div class="terminal-wrapper terminal-collapsed" id="terminal-wrapper">
  <div class="terminal-resize" id="terminal-resize" hidden tabindex="0" role="separator"
       aria-label="Resize activity panel" aria-controls="terminal-content" aria-orientation="horizontal"
       title="Drag to resize, or use the Up and Down arrow keys"></div>
  <div class="terminal-header" id="terminal-header">
    <button type="button" class="terminal-disclosure" id="terminal-toggle" disabled aria-label="Activity"
            aria-expanded="false" aria-controls="terminal-content">
      <span class="material-icons terminal-icon" aria-hidden="true">timeline</span>
      <span class="terminal-title">Activity</span>
      <span class="terminal-status" id="terminal-status">No updates yet</span>
      <span class="terminal-badge" id="terminal-badge" hidden>
        <span class="terminal-badge-dot"></span>
        <span id="terminal-badge-text"></span>
      </span>
      <span class="material-icons terminal-toggle" aria-hidden="true">expand_less</span>
    </button>
    <button type="button" class="terminal-action terminal-stop" id="terminal-stop-btn" hidden
            aria-label="Stop operation" title="Stop operation">
      <span class="material-icons" aria-hidden="true">stop_circle</span><span class="terminal-action-label">Stop</span>
    </button>
    <div class="terminal-actions" id="terminal-actions" hidden>
      <button type="button" class="terminal-action terminal-jump" id="terminal-jump" hidden
              aria-label="Latest updates" title="Jump to the latest updates">
        <span class="material-icons" aria-hidden="true">arrow_downward</span>
        <span class="terminal-action-label">Latest updates</span>
      </button>
      <button type="button" class="terminal-action" id="terminal-copy-all" disabled
              aria-label="Copy log" title="Copy the full log, including collapsed details">
        <span class="material-icons" aria-hidden="true">content_copy</span>
        <span class="terminal-action-label">Copy log</span>
      </button>
      <button type="button" class="terminal-action" id="terminal-clear" disabled
              aria-label="Clear view" title="Clear this view without deleting saved logs">
        <span class="material-icons" aria-hidden="true">delete_outline</span>
        <span class="terminal-action-label">Clear view</span>
      </button>
    </div>
  </div>
  <div class="terminal-content" id="terminal-content" hidden tabindex="0" role="region" aria-label="Activity updates">
    <div class="terminal-empty" id="terminal-empty">
      <span class="material-icons terminal-empty-icon" aria-hidden="true">history</span>
      <strong>No updates to show</strong>
      <span>Progress and results from your tasks will appear here.</span>
    </div>
    <div id="terminal-entries"><!-- activity entries --></div>
  </div>
</div>
"""

_TERMINAL_JS = """\
(() => {
    const byId = id => document.getElementById(`terminal-${id}`);
    const wrap = byId("wrapper");
    const toggle = byId("toggle");
    const handle = byId("resize");
    const content = byId("content");
    const entries = byId("entries");
    const empty = byId("empty");
    const summary = byId("status");
    const badge = byId("badge");
    const badgeText = byId("badge-text");
    const stop = byId("stop-btn");
    const actions = byId("actions");
    const copyAll = byId("copy-all");
    const clear = byId("clear");
    const jump = byId("jump");
    let following = true;

    function syncScroll() {
        if (following && !content.hidden) content.scrollTop = content.scrollHeight;
        jump.hidden = following;
    }

    function syncEntries() {
        const count = entries.children.length;
        empty.hidden = count > 0;
        copyAll.disabled = clear.disabled = !count;
        summary.textContent = count ? `${count} ${count === 1 ? "update" : "updates"}` : "No updates yet";
        syncScroll();
    }

    function setCollapsed(collapsed) {
        wrap.classList.toggle("terminal-collapsed", collapsed);
        toggle.setAttribute("aria-expanded", String(!collapsed));
        content.hidden = handle.hidden = actions.hidden = collapsed;
        syncScroll();
    }

    window.__termExpand = () => {
        following = true;
        setCollapsed(false);
    };
    window.__termAppend = html => {
        entries.insertAdjacentHTML("beforeend", html);
        syncEntries();
    };
    window.__termTask = (label, canStop) => {
        badge.hidden = !label;
        summary.hidden = Boolean(label);
        if (badgeText.textContent !== label) badge.title = badgeText.textContent = label;
        stop.hidden = !canStop;
    };
    toggle.addEventListener("click", () => setCollapsed(!content.hidden));
    content.addEventListener("scroll", () => {
        if (content.hidden) return;
        following = content.scrollHeight - content.scrollTop - content.clientHeight < 24;
        jump.hidden = following;
    });
    jump.addEventListener("click", () => {
        content.focus({preventScroll: true});
        following = true;
        syncScroll();
    });
    clear.addEventListener("click", () => {
        entries.replaceChildren();
        content.focus({preventScroll: true});
        following = true;
        syncEntries();
    });

    function notify(message, type) {
        Quasar.Notify.create({message, type, position: "top"});
    }

    function logText(row) {
        const time = row.querySelector(".terminal-time").textContent;
        const message = (row.querySelector(".terminal-original") || row.querySelector(".terminal-msg")).textContent;
        return `${time}  ${row.dataset.category.toUpperCase()}  ${message}`;
    }

    async function copy(text) {
        try {
            await navigator.clipboard.writeText(text);
        } catch (error) {
            console.warn("Could not copy activity:", error);
            notify("Clipboard unavailable. Select and copy the activity text instead.", "warning");
            return;
        }
        notify("Copied to clipboard.", "positive");
    }

    copyAll.addEventListener("click", () => copy(Array.from(entries.children, logText).join("\\n")));
    entries.addEventListener("click", event => {
        const button = event.target.closest(".terminal-copy");
        if (button) copy(logText(button.closest(".terminal-line")));
    });
    entries.addEventListener("toggle", event => {
        if (!event.target.open) return;
        const row = event.target.closest(".terminal-line");
        if (!row) return;
        // Show the first diagnostic lines below the headline, even at the bottom of the log.
        const panel = content.getBoundingClientRect();
        const rect = row.getBoundingClientRect();
        if (rect.bottom > panel.bottom) content.scrollTop += rect.top - panel.top - 4;
    }, true);
    stop.addEventListener("click", async () => {
        stop.disabled = true;
        try {
            const response = await fetch("/api/cancel-task", {method: "POST"});
            if (!response.ok) throw new Error(`Stop returned HTTP ${response.status}`);
            stop.hidden = true;
        } catch (error) {
            console.warn("Could not stop activity:", error);
            notify("Could not request a stop. Try again.", "warning");
        } finally {
            stop.disabled = false;
        }
    });

    const maxHeight = () => Math.floor(window.innerHeight * 0.7);
    const minHeight = () => Math.min(144, maxHeight());
    function setHeight(height) {
        const size = Math.min(maxHeight(), Math.max(minHeight(), height));
        wrap.style.setProperty("--activity-open-height", `${size}px`);
    }

    let startY, startHeight;
    handle.addEventListener("pointerdown", event => {
        if (!event.isPrimary || event.button !== 0) return;
        event.preventDefault();
        handle.focus({preventScroll: true});
        handle.setPointerCapture(event.pointerId);
        startY = event.clientY;
        startHeight = wrap.offsetHeight;
    });
    handle.addEventListener("pointermove", event => {
        if (handle.hasPointerCapture(event.pointerId)) setHeight(startHeight + startY - event.clientY);
    });
    handle.addEventListener("keydown", event => {
        const heights = {
            ArrowUp: wrap.offsetHeight + 24, ArrowDown: wrap.offsetHeight - 24,
            Home: minHeight(), End: maxHeight(),
        };
        if (!Object.hasOwn(heights, event.key)) return;
        event.preventDefault();
        event.stopPropagation();
        setHeight(heights[event.key]);
    });
    new ResizeObserver(() => {
        if (content.hidden) return;
        handle.setAttribute("aria-valuemin", minHeight());
        handle.setAttribute("aria-valuemax", maxHeight());
        handle.setAttribute("aria-valuenow", wrap.offsetHeight);
        syncScroll();
    }).observe(wrap);

    syncEntries();
    toggle.disabled = false;
    const url = new URL(window.location.href);
    if (url.searchParams.get("terminal") === "open") {
        window.__termExpand();
        url.searchParams.delete("terminal");
        window.history.replaceState(window.history.state, "", url);
    }
})();
"""


def _build_terminal(update_activity: Callable[[dict[str, Any], str], None] | None = None):
    """Dock the live activity panel below the page content."""
    entries, count = activity_log.get_entries_since(0)
    with ui.footer(wrap=False).classes("activity-footer"):
        ui.html(
            _TERMINAL_HTML.replace("<!-- activity entries -->", _format_terminal_entries(entries)),
            sanitize=False,
        ).classes("w-full")
    ui.run_javascript(_TERMINAL_JS)

    seen = [count]
    shown_pause: Future[_OracleDecision] | None = None
    recovery_dialog = None

    def _poll():
        nonlocal shown_pause, recovery_dialog
        new_entries, new_count = activity_log.get_entries_since(seen[0])
        state = activity_log.get_state()
        js: list[str] = []
        with _task_lock:
            pause = _oracle_pause
        decision = pause[2] if pause and not pause[2].done() else None
        if decision is not shown_pause:
            if recovery_dialog is not None:
                recovery_dialog.delete()
                recovery_dialog = None
            shown_pause = decision
            if pause and decision is not None:
                js.append("if(window.__termExpand)window.__termExpand();")
                recovery_dialog = _show_oracle_recovery(pause[1], decision)

        if new_entries:
            for entry in new_entries:
                if "[CREDENTIALS_REJECTED]" in entry.message:
                    ui.notify(
                        "Oracle rejected your saved sign-in. Update your password in Settings, "
                        "or sign in manually in the browser to continue.",
                        type="warning", timeout=0, close_button=True,
                    )
            js.append(f"window.__termAppend({json.dumps(_format_terminal_entries(new_entries))});")
            seen[0] = new_count

        active = state["active_task"]
        details = [state["progress_label"]] if state["progress_label"] else []
        if (progress := state["progress"]) is not None:
            percent = 100 if progress == 1.0 else min(99, round(progress * 100))
            details.insert(0, f"{percent}%")
        stopping = state["cancel_requested"]
        badge_text = f"{active} ({', '.join(details)})" if active and details else active
        if active and stopping:
            badge_text = f"Stopping {active}..."
        js.append(f"window.__termTask({json.dumps(badge_text)}, {json.dumps(bool(active) and not stopping)});")

        if update_activity:
            status = " · ".join(details)
            if pause and decision is not None:
                issue = pause[1]
                if isinstance(issue, ActivitySummary):
                    status = f"Paused: {issue.headline}"
                elif isinstance(issue, OracleDraftReview):
                    status = "Paused: Choose an Oracle draft"
                else:
                    status = "Paused: Review card selection"
            update_activity(state, status)

        processing_items = state["processing_items"]
        processing_items.update(
            f"receipt:{_receipt_activity_key(path)}"
            for path, scan in activity_log.get_receipt_scans().items() if scan == "scanning"
        )
        processing = json.dumps(list(processing_items))
        waiting = json.dumps(state["waiting_items"] if active == "Scan & Match" and state["phase"] == "receipt_scan" else ())
        js.append(
            f'{{const items = new Set({processing}), waiting = new Set({waiting});'
            'document.querySelectorAll("[data-processing-item]").forEach(cell => {'
            'const busy = items.has(cell.dataset.processingItem);'
            'cell.toggleAttribute("data-processing", busy);'
            'cell.toggleAttribute("data-waiting", !busy && waiting.has(cell.dataset.processingItem) '
            '&& cell.hasAttribute("data-waits-for-receipts"));'
            '});}'
        )

        if js:
            ui.run_javascript("\n".join(js))

    ui.timer(0.5, _poll)


def _await_oracle_decision(task_name: str, issue: _OracleIssue) -> _OracleDecision:
    global _oracle_pause
    decision: Future[_OracleDecision] = Future()
    with _task_lock:
        _oracle_pause = (task_name, issue, decision)
    try:
        while not activity_log.is_cancel_requested():
            try:
                answer = decision.result(timeout=0.25)
                return False if activity_log.is_cancel_requested() else answer
            except FutureTimeout:
                continue
        return False
    finally:
        with _task_lock:
            _oracle_pause = None


def _show_oracle_recovery(issue: _OracleIssue, decision: Future[_OracleDecision]):
    def respond(answer: _OracleDecision) -> None:
        if not decision.done():
            decision.set_result(answer)
        dialog.close()

    if isinstance(issue, OracleDraftReview):
        heading = "Choose an Oracle draft"
    elif isinstance(issue, CardSelectionReview):
        heading = "Review card selection"
    else:
        heading = "Oracle automation paused"
    with ui.dialog().props(f'persistent seamless position=top aria-label="{heading}"') as dialog:
        with ui.card().classes("w-full max-w-lg gap-3"):
            ui.label(heading).classes("text-lg font-bold")
            if isinstance(issue, OracleDraftReview):
                ui.label("The app couldn't verify the previous draft. No Oracle report has been changed.")
                ui.label(f"Looking for: {issue.purpose}").classes("text-sm break-words")
                options = {
                    draft.number: " · ".join((draft.purpose or "No Purpose shown", *draft.details, draft.number))
                    for draft in issue.drafts
                }
                with ui.column().classes("w-full gap-2 overflow-auto").style("max-height:35vh"):
                    choice = ui.radio(options).classes("w-full").props('aria-label="Editable Oracle drafts"')
                ui.label(
                    "If none of these is the draft you want, cancel. You can start a new draft on Submit."
                ).classes("text-sm")
                action = "Reopen selected draft"
            elif isinstance(issue, CardSelectionReview):
                ui.label(issue.message).classes("font-semibold")
                ui.label("These charges will stay in the app and be left out of this draft.")
                with ui.column().classes("w-full gap-2 overflow-auto text-sm").style("max-height:35vh"):
                    for charge in issue.excluded:
                        ui.label(charge)
                ui.label("Check the card account in Oracle. To refresh the list, cancel and use Scrape Transactions.")
                action = f"Continue with {issue.matched} matched"
            else:
                ui.label(issue.headline).classes("font-semibold break-words")
                if issue.guidance:
                    ui.label(issue.guidance).classes("break-words")
                ui.label("Choose Try Again when ready. Details are in Activity.").classes("text-sm").style(
                    "color:var(--text-muted)"
                )
                action = "Try Again"
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Cancel Operation", on_click=lambda: respond(False)).props("flat no-caps")
                if isinstance(issue, OracleDraftReview):
                    def reopen() -> None:
                        selected = choice.value
                        if isinstance(selected, str) and selected in options:
                            respond(selected)

                    button = ui.button(action, on_click=reopen).props("unelevated no-caps color=primary")
                    button.set_enabled(False)
                    choice.on_value_change(lambda event: button.set_enabled(event.value in options))
                else:
                    ui.button(action, on_click=lambda: respond(True)).props("unelevated no-caps color=primary")
    dialog.open()
    return dialog


_ACTIVITY_CATEGORY_LABELS = {
    "info": "Update",
    "step": "Progress",
    "llm": "Receipt AI",
    "cache": "Saved result",
    "match": "Matching",
    "warning": "Needs attention",
    "error": "Error",
    "success": "Complete",
}


def _format_terminal_entries(entries: list[LogEntry]) -> str:
    """Render activity entries, keeping their original categories for copying."""
    parts: list[str] = []
    for e in entries:
        ts = time.strftime("%H:%M:%S", time.localtime(e.timestamp))
        cat = escape(e.category)
        label = escape(_ACTIVITY_CATEGORY_LABELS.get(e.category, e.category.capitalize()))
        summary = e.summary or summarize_activity(e.category, e.message, e.task_name)
        headline = escape(summary.headline)
        if e.receipt_path is not None:
            target = _activity_target("/documents", receipt=_receipt_activity_key(e.receipt_path), terminal="open")
            headline = (
                f'<a class="terminal-link" href="{escape(target)}" '
                f'title="Open receipt in Documents">{headline}</a>'
            )
        if summary.headline == e.message and not summary.guidance:
            message_html = f'<span class="terminal-msg">{headline}</span>'
        else:
            guidance = f'<div class="terminal-guidance">{escape(summary.guidance)}</div>' if summary.guidance else ""
            message_html = (
                f'<div class="terminal-msg terminal-summary"><strong>{headline}</strong>{guidance}'
                f'<details><summary>{escape(summary.details_label)}</summary>'
                f'<div class="terminal-original">{escape(e.message)}</div></details></div>'
            )
        parts.append(
            f'<div class="terminal-line terminal-{cat}" data-category="{cat}">'
            f'<span class="terminal-time">{ts}</span>'
            f'<span class="terminal-cat">{label}</span>'
            f'{message_html}'
            '<button type="button" class="terminal-action terminal-copy" '
            'aria-label="Copy activity update" title="Copy this update, including collapsed details">'
            '<span class="material-icons" aria-hidden="true">content_copy</span></button>'
            f'</div>'
        )
    return "".join(parts)


# ---------------------------------------------------------------------------
# Image serving — receipts live anywhere on the filesystem
# ---------------------------------------------------------------------------

from fastapi import Request, UploadFile  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response  # noqa: E402


@app.get("/api/image")
async def serve_image(path: str, thumbnail: bool = False) -> Response:
    p = Path(path).expanduser()
    suffix = p.suffix.lower()
    if suffix in HTML_RECEIPT_EXTENSIONS:
        return Response(status_code=404, content="Not found")
    if not thumbnail and suffix in {".heic", ".heif", ".tiff", ".tif"}:
        try:
            data = await asyncio.wrap_future(IMAGE_THUMBNAIL_RENDERER.submit(converted_photo, p))
            return Response(content=data, media_type="image/jpeg")
        except (OSError, ValueError, Image.DecompressionBombError):
            return Response(status_code=422, content="Could not render receipt")
    if not thumbnail:
        if await run.io_bound(p.is_file):
            return FileResponse(p, headers={"X-Content-Type-Options": "nosniff"})
        return Response(status_code=404, content="Not found")
    try:
        png_bytes = await asyncio.wrap_future(IMAGE_THUMBNAIL_RENDERER.submit(image_thumbnail, p))
        return Response(content=png_bytes, media_type="image/png")
    except FileNotFoundError:
        return Response(status_code=404, content="Not found")
    except (OSError, ValueError, Image.DecompressionBombError):
        return Response(status_code=422, content="Could not render image thumbnail")


@app.get("/api/pdf-thumb")
async def serve_pdf_thumb(path: str, thumbnail: bool = False) -> Response:
    """Return a PNG thumbnail of a PDF or static HTML receipt."""
    p = Path(path).expanduser()
    if p.suffix.lower() not in RECEIPT_DOCUMENT_EXTENSIONS:
        return Response(status_code=404, content="Not found")
    try:
        png_bytes = await asyncio.wrap_future(PDF_RENDERER.submit(pdf_thumbnail, p, thumbnail))
        return Response(content=png_bytes, media_type="image/png")
    except FileNotFoundError:
        return Response(status_code=404, content="Not found")
    except HtmlReceiptError as exc:
        return Response(status_code=422, content=str(exc), media_type="text/plain")
    except (OSError, RuntimeError, ValueError, IndexError):
        return Response(status_code=500, content="Could not render PDF thumbnail")


ALLOWED_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".tif", ".tiff", ".eml",
} | RECEIPT_DOCUMENT_EXTENSIONS


@app.post("/api/upload")
async def api_upload(files: list[UploadFile]) -> JSONResponse:
    imported: list[str] = []
    accepted = 0
    for f in files:
        filename = Path(f.filename or "").name
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            continue
        if ext == ".eml":
            if paths := await asyncio.to_thread(svc.import_email_content, await f.read(32 * 1024 * 1024 + 1)):
                imported.extend(paths)
                accepted += 1
        elif dest := svc.import_uploaded_content(filename, await f.read()):
            imported.append(dest)
            accepted += 1
    return JSONResponse({"imported": imported, "count": len(imported), "accepted": accepted})


def _request_task_cancel() -> None:
    activity_log.request_cancel()
    activity_log.emit("info", "Stop requested — finishing current item…")


@app.post("/api/cancel-task")
async def api_cancel_task() -> JSONResponse:
    """Request cancellation of the current background task."""
    _request_task_cancel()
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# Custom CSS
# ---------------------------------------------------------------------------

_GOOGLE_FONTS_HTML = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link rel="stylesheet"'
    ' href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700'
    "&display=swap"
    '" media="print" onload="this.media=\'all\'">'
)

CUSTOM_CSS = """

:root {
    color-scheme: light;
    --color-high: #16a34a;
    --color-medium: #d97706;
    --color-low: #dc2626;
    --color-unmatched: #6b7280;

    --bg-page: #f1f5f9;
    --bg-card: #ffffff;
    --bg-surface: #f8fafc;
    --bg-row-hover: #f8fafc;
    --bg-row-hover-blue: #f0f7ff;
    --bg-row-selected: #eff6ff;

    --text-primary: #0f172a;
    --text-secondary: #1e293b;
    --text-body: #334155;
    --text-muted: #64748b;
    --text-subtle: #94a3b8;

    --border-default: #e2e8f0;
    --border-subtle: #f1f5f9;

    --badge-high-bg: #dcfce7;
    --badge-high-color: #15803d;
    --badge-medium-bg: #fef3c7;
    --badge-medium-color: #b45309;
    --badge-low-bg: #fee2e2;
    --badge-low-color: #b91c1c;
    --badge-unmatched-bg: #f1f5f9;
    --badge-unmatched-color: #64748b;
}

:root.ea-dark {
    color-scheme: dark;
    --bg-page: #0a1628;
    --bg-card: #1e293b;
    --bg-surface: #162032;
    --bg-row-hover: #243147;
    --bg-row-hover-blue: #1a2f4a;
    --bg-row-selected: #1a2f4a;

    --text-primary: #f1f5f9;
    --text-secondary: #e2e8f0;
    --text-body: #cbd5e1;
    --text-muted: #94a3b8;
    --text-subtle: #64748b;

    --border-default: #334155;
    --border-subtle: #253347;

    --badge-high-bg: rgba(22,163,74,0.15);
    --badge-high-color: #4ade80;
    --badge-medium-bg: rgba(217,119,6,0.15);
    --badge-medium-color: #fbbf24;
    --badge-low-bg: rgba(220,38,38,0.15);
    --badge-low-color: #f87171;
    --badge-unmatched-bg: rgba(100,116,139,0.15);
    --badge-unmatched-color: #94a3b8;
}

html, body {
    background: var(--bg-page) !important;
}

body {
    font-family: 'Inter', system-ui, -apple-system, sans-serif !important;
    color: var(--text-primary);
}

@view-transition { navigation: auto; }
::view-transition-group(root),
::view-transition-old(root),
::view-transition-new(root) {
    animation: none;
    mix-blend-mode: normal;
}
/* Keep the outgoing view still until the new shell mounts, then cut to it. */
html:not(.ea-view-ready)::view-transition-old(root) {
    animation: ea-hold-view 2s step-end;
    z-index: 1;
}
@keyframes ea-hold-view { to { opacity: 0; } }

.ea-view-loading {
    position: fixed;
    inset: 0 0 auto;
    padding: 14px 16px;
    border-bottom: 1px solid var(--border-default);
    background: var(--bg-card);
    color: var(--text-secondary);
    font-size: 0.875rem;
}
.ea-view-loading[role="alert"] { z-index: 10000; }
.ea-view-loading button { margin-left: 8px; text-decoration: underline; cursor: pointer; }
.ea-view-ready .ea-view-loading { display: none; }

.q-drawer--left { background: #ffffff !important; border-right: 1px solid #e2e8f0; }
html.ea-dark .q-drawer--left { background: #0f172a !important; border-right: 1px solid rgba(255,255,255,0.07); }
/* Left nav drawer: never reserve space for a horizontal scrollbar. Windows shows one
   even when not needed; macOS overlay scrollbars hide it. */
.q-drawer--left .q-drawer__content { overflow-x: hidden !important; }
/* Make the nav content a full-height flex column so the flex:1 spacer can push the
   SETTINGS section to the bottom of the sidebar. */
.q-drawer--left .q-drawer__content > .nicegui-content {
    height: 100%;
    display: flex;
    flex-direction: column;
}
.detail-workspace-shell {
    width: 100%;
    container: detail-workspace / inline-size;
}
.nicegui-content:has(> .detail-workspace-shell) { gap: 0; }
.nicegui-content:has(> .detail-workspace-shell) > .report-header-bar {
    padding-inline: clamp(12px, 2vw, 24px);
}
.detail-workspace {
    --detail-list-min: 480px;
    --detail-rail-min: 320px;
    display: flex;
    align-items: flex-start;
}
.detail-workspace > .page-container {
    flex: 1 1 0;
    max-width: none;
    padding-inline: clamp(12px, 2vw, 24px);
}
.detail-side-drawer {
    --detail-rail-gutter: clamp(14px, 4vw, 20px);
    flex: none;
    order: 1;
    position: sticky;
    top: var(--table-sticky-top, 0px);
    width: clamp(var(--detail-rail-min), var(--detail-rail-width, 440px), calc(100% - var(--detail-list-min)));
    height: max(48px, calc(100dvh - var(--table-sticky-top, 0px) - var(--activity-panel-height, 0px)));
    box-sizing: border-box;
    border-inline-start: 1px solid var(--border-default);
    background: var(--bg-card);
    display: flex;
    flex-direction: column;
    color: var(--text-primary);
}
.detail-rail-resize {
    position: absolute;
    inset: 0 auto 0 -8px;
    z-index: 1;
    display: grid;
    place-items: center;
    width: 16px;
    cursor: col-resize;
    touch-action: none;
    user-select: none;
}
.detail-rail-resize::before {
    content: "";
    width: 4px;
    height: 32px;
    border-radius: 4px;
    background: var(--text-muted);
}
.detail-rail-resize:is(:hover, :active, :focus-visible)::before { background: #3b82f6; }
.detail-rail-resize:focus-visible { outline: 2px solid #3b82f6; outline-offset: -2px; }
.detail-side-drawer:not(.detail-rail-expanded) .detail-rail-contract,
.detail-rail-expanded .detail-rail-expand { display: none; }
@container detail-workspace (max-width: 820px) {
    .detail-side-drawer {
        position: fixed;
        top: auto;
        inset-inline-end: 0;
        inset-block-end: var(--activity-panel-height, 0px);
        width: min(100%, 440px);
        max-height: 55dvh;
        z-index: 12;
        border-top: 1px solid var(--border-default);
        box-shadow: 0 -4px 18px rgba(0, 0, 0, 0.12);
    }
    .detail-rail-resize, .detail-rail-width-button { display: none !important; }
}
.detail-rail-toolbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-shrink: 0;
    padding: 8px var(--detail-rail-gutter);
    border-bottom: 1px solid var(--border-default);
    background: var(--bg-surface);
}
.detail-rail-toolbar .q-btn { min-width: 32px; min-height: 32px; }
.detail-rail-title {
    margin: 0;
    font-size: 0.95rem;
    font-weight: 650;
    line-height: 1.4;
}
.detail-rail-scroll {
    flex: 1 1 auto;
    min-height: 0;
    overflow-x: hidden;
    overflow-y: auto;
    overscroll-behavior-y: contain;
}

.nicegui-content {
    padding: 0 !important;
}

.page-container {
    max-width: 1400px;
    margin: 0 auto;
    padding: 32px 40px 24px;
    box-sizing: border-box;
    width: 100%;
    min-width: 0;
}

/* Title + primary actions: wrap so buttons are never clipped at the window edge */
.page-hero-row {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    gap: 1rem 1.5rem;
    width: 100%;
    max-width: 100%;
    box-sizing: border-box;
    margin-bottom: 1.5rem;
}
.page-hero-title {
    min-width: 0;
    flex: 1 1 200px;
}
.page-hero-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: flex-end;
    gap: 0.75rem;
    margin-left: auto;
    max-width: 100%;
    min-width: 0;
}
.page-hero-actions.column-end {
    align-items: flex-end;
}
.page-hero-actions.is-stack {
    flex-direction: column;
    align-items: flex-end;
    align-self: flex-end;
}

.dashboard {
    --dashboard-accent: #304fbf;
    display: grid;
    gap: 16px;
    padding-top: clamp(24px, 4vw, 44px);
    padding-inline: clamp(16px, 4vw, 40px);
    max-width: 1220px;
}
html.ea-dark .dashboard { --dashboard-accent: #a8c1ff; }
.dashboard h1, .dashboard h2 { margin: 0; color: var(--text-primary); font-weight: 700; }
.dashboard h1 { font-size: clamp(1.8rem, 4vw, 2.55rem); line-height: 1.13; letter-spacing: -0.045em; }
.dashboard h2 { font-size: 1rem; line-height: 1.25; letter-spacing: -0.015em; }
.dashboard-heading { margin-bottom: 4px; }
.dashboard-heading .dashboard-muted { margin-top: 6px; }
.dashboard-muted { color: var(--text-muted); }
.dashboard-eyebrow {
    font-size: .69rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: .12em;
    color: var(--dashboard-accent);
}
.dashboard-hero, .dashboard-details {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
    gap: 16px;
}
.dashboard-hero, .dashboard-snapshot, .dashboard-panel {
    background: var(--bg-card);
    border: 1px solid var(--border-default);
    border-radius: 14px;
}
.dashboard-hero {
    padding: clamp(14px, 3vw, 24px);
    align-items: center;
    background: linear-gradient(120deg, var(--bg-row-selected), var(--bg-card) 80%);
}
.dashboard-next { display: grid; gap: 6px; justify-items: start; min-width: 0; }
.dashboard-next h2 { font-size: clamp(1.25rem, 2.6vw, 1.65rem); }
.dashboard-next .dashboard-action { margin-top: 7px; }
.dashboard .dashboard-primary { background: #2d49b3; color: #fff; border-radius: 8px; }
.dashboard-drop {
    display: flex;
    align-items: center;
    gap: 10px 12px;
    flex-wrap: wrap;
    min-width: 0;
    padding: clamp(12px, 2vw, 18px);
    border: 1px dashed var(--dashboard-accent);
    border-radius: 10px;
    background: var(--bg-card);
}
.dashboard-drop .q-icon { color: var(--dashboard-accent); }
.dashboard-drop .q-btn { margin-inline-start: auto; }
.dashboard-snapshot {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
}
.dashboard-stat {
    display: block;
    min-width: 0;
    padding: 11px clamp(9px, 2vw, 17px);
    color: var(--text-primary);
    text-decoration: none;
    overflow-wrap: anywhere;
}
.dashboard-stat + .dashboard-stat { border-inline-start: 1px solid var(--border-default); }
.dashboard-stat:hover { background: var(--bg-row-hover-blue); border-radius: 12px; }
.dashboard-stat:focus-visible { outline: 2px solid var(--dashboard-accent); outline-offset: -2px; border-radius: 12px; }
.dashboard-number { font-size: clamp(1.3rem, 3vw, 1.7rem); font-weight: 700; line-height: 1.2; font-variant-numeric: tabular-nums; }
.dashboard-panel { padding: 16px; min-width: 0; }
.dashboard-panel-header { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; justify-content: space-between; margin-bottom: 10px; }
.dashboard-pill { border-radius: 999px; border: 1px solid var(--border-default); padding: 3px 8px; }
.dashboard-progress { margin-bottom: 8px; }
.dashboard-link { color: var(--dashboard-accent); font-weight: 600; text-decoration: underline; }
.dashboard details summary { cursor: pointer; margin-top: 6px; }

.confidence-badge {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 10px;
    border-radius: 20px;
    font-size: 0.75rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.03em;
}
.badge-high { background: var(--badge-high-bg); color: var(--badge-high-color); }
.badge-medium { background: var(--badge-medium-bg); color: var(--badge-medium-color); }
.badge-low { background: var(--badge-low-bg); color: var(--badge-low-color); }
.badge-unmatched { background: var(--badge-unmatched-bg); color: var(--badge-unmatched-color); }

.data-table-scroll { width: 100%; min-width: 0; overflow-x: auto; }
.receipt-grid {
    display: grid;
    grid-template-columns: var(--ea-column-tracks, var(--ea-default-column-tracks));
    align-items: center;
    border-left: 3px solid transparent; /* Reserve the status accent in every grid. */
}
.table-selection-slot {
    display: grid;
    overflow-anchor: none;
}
.table-selection-slot:not(:has(> .table-selection-empty)) {
    position: sticky;
    top: var(--table-sticky-top, 0px);
    z-index: 11;
}
.table-selection-slot > * { grid-area: 1 / 1; }
.table-selection-empty,
.table-selection-toolbar:not(.table-selection-empty) + .table-selection-hint {
    visibility: hidden;
}
.table-selection-toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 2px 12px;
    padding: 4px 10px;
    border: 1px solid var(--border-default);
    border-radius: 8px 8px 0 0;
    background: var(--bg-row-selected);
    color: var(--text-primary);
}
.table-selection-count { min-width: 13ch; white-space: nowrap; }
.table-selection-toolbar .q-btn { min-height: 32px; }
.table-selection-toolbar .selection-destructive { color: var(--badge-low-color); }
.receipt-table-heading-scroll {
    position: sticky;
    top: var(--table-sticky-top, 0px);
    z-index: 10;
    overflow-x: auto;
    scrollbar-width: none;
}
.receipt-table-heading-scroll::-webkit-scrollbar { display: none; }
.table-selection-slot:not(:has(> .table-selection-empty)) + .receipt-table-heading-scroll {
    top: calc(var(--table-sticky-top, 0px) + var(--receipt-selection-height, 0px));
}
.receipt-list-header,
.receipt-list-rows { min-width: var(--ea-column-min-width, var(--ea-default-column-min-width)); }
.receipt-list-header {
    padding: 8px 0;
    font-size: 0.7rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--text-muted);
    background: var(--bg-surface);
    border-bottom: 2px solid var(--border-default);
}
.receipt-grid > .q-checkbox { margin: 0 0 0 4px; padding: 0; min-height: 0; }
.receipt-list-header > .sortable-header { padding-block: 4px; border-radius: 4px; }
.receipt-picker-scroll { flex: 1 1 0; min-height: 0; overflow: auto; }
.receipt-picker-scroll .receipt-list-header { position: sticky; top: 0; z-index: 1; }

.receipt-card {
    background: var(--bg-card);
    border-radius: 12px;
    overflow: hidden;
    margin-bottom: 8px;
    user-select: none;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08);
    transition: all 0.2s;
    cursor: pointer;
}
.receipt-card:hover {
    box-shadow: 0 8px 24px rgba(0,0,0,0.12);
    transform: translateY(-2px);
}
.receipt-card.receipt-unavailable { background: var(--bg-surface); }
.receipt-unavailable .receipt-cells > div:not(.receipt-status),
.receipt-unavailable .receipt-thumbnail { filter: grayscale(1); opacity: 0.65; }
.receipt-card.receipt-checked { background: var(--bg-row-selected); }
.receipt-card.receipt-selected,
.receipt-import-highlight > .receipt-card {
    box-shadow: 0 0 0 2px #3b82f6, 0 2px 8px rgba(59,130,246,0.15);
    transform: none;
}
.receipt-import-highlight > .receipt-card { background: var(--bg-row-selected); }
.receipt-card .remove-doc { opacity: 0; }
.receipt-card:hover .remove-doc { opacity: 1; color: #94a3b8; }
.receipt-card:hover .remove-doc:hover { color: #ef4444; background: #fef2f2; }
.receipt-thumbnail {
    min-width: 0;
    height: 56px;
    position: relative;
    overflow: hidden;
    display: grid;
    place-items: center;
    background: var(--border-subtle);
}
.receipt-thumbnail img {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: cover;
    visibility: hidden;
}
.receipt-thumbnail.preview-ready img { visibility: visible; }
.receipt-thumbnail.preview-ready .q-icon { visibility: hidden; }
.receipt-cells { display: contents; }
.receipt-cells > div { padding-block: 8px; }
.receipt-cells > div,
.receipt-list-header > .sortable-header { padding-inline: 8px; }
.receipt-grid .receipt-vendor { padding-inline: 16px; }
.receipt-grid .receipt-scanned {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 4px;
    padding-inline: 0;
    white-space: nowrap;
}
.receipt-scan-check { font-size: 1.125rem; color: var(--badge-high-color); }
.receipt-scan-progress { font-size: 1.125rem; color: var(--text-muted); }
.receipt-scan-progress.is-scanning { color: var(--text-primary); animation: row-spin 0.8s linear infinite; }
.receipt-grid .receipt-status { padding-inline: 8px; }
.receipt-cells > .receipt-vendor { overflow: hidden; }
.receipt-vendor > div { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.receipt-translation { display: inline-flex; max-width: 100%; align-items: baseline; gap: 0.35rem; }
.receipt-translation-value { min-width: 0; overflow-wrap: anywhere; }
.receipt-vendor .receipt-translation-value,
.match-receipt-cell .receipt-translation-value { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.receipt-translation-toggle {
    flex: none;
    padding: 0;
    border: 0;
    background: none;
    color: #1d4ed8;
    cursor: pointer;
    font-size: 0.7rem;
    font-weight: 500;
    text-decoration: underline;
    white-space: nowrap;
}
html.ea-dark .receipt-translation-toggle { color: #93c5fd; }
.receipt-translation-toggle:focus-visible { outline: 2px solid currentColor; outline-offset: 1px; }
.receipt-status span.receipt-status-badge {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 8px;
    border-radius: 12px;
    font-size: 0.7rem;
    font-weight: 600;
}
.receipt-status-badge .material-icons { font-size: 0.85rem; }
.sortable-header.receipt-sort-active { color: #3b82f6; background: var(--bg-row-selected); }

.match-card {
    background: var(--bg-card);
    border-radius: 16px;
    box-shadow: 0 2px 8px rgba(0,0,0,0.08);
    overflow: hidden;
}

.match-grid {
    display: grid;
    grid-template-columns: var(--ea-column-tracks, var(--ea-default-column-tracks));
    min-width: var(--ea-column-min-width, var(--ea-default-column-min-width));
    padding-inline: 12px;
    align-items: center;
}
.table-row-selected { background: var(--bg-row-selected); }
.match-list {
    background: var(--bg-card);
    border-radius: 12px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08);
}
.match-list-toolbar { position: sticky; left: 0; }
.sortable-header.match-sort-active { color: #3b82f6; background: var(--bg-row-selected); }
.match-receipt-cell { display: flex; align-items: center; gap: 6px; min-width: 0; }
.match-receipt-cell .receipt-thumbnail { flex: 0 0 32px; height: 28px; border-radius: 4px; }
.match-receipt-cell .receipt-thumbnail .q-icon { font-size: 1rem; }
.match-receipt-preview {
    aspect-ratio: 1;
    max-height: 620px;
}

.doc-detail-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.82rem;
}
.doc-detail-table th {
    text-align: left;
    padding: 6px 10px;
    font-weight: 600;
    font-size: 0.7rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--text-muted);
    background: var(--bg-surface);
    border-bottom: 1px solid var(--border-default);
}
.doc-detail-table td {
    padding: 6px 10px;
    color: var(--text-body);
    border-bottom: 1px solid var(--border-subtle);
    vertical-align: top;
}
.doc-detail-table tr:last-child td { border-bottom: none; }
.doc-detail-label { color: var(--text-muted); font-weight: 500; font-size: 0.78rem; white-space: nowrap; }
.doc-detail-value { font-weight: 500; }

.match-table {
    width: 100%;
    border-collapse: separate;
    border-spacing: 0;
    background: var(--bg-card);
    border-radius: 12px;
    overflow: hidden;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08);
}
.match-table th {
    padding: 12px 16px;
    text-align: left;
    font-size: 0.7rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--text-muted);
    background: var(--bg-surface);
    border-bottom: 1px solid var(--border-default);
    white-space: nowrap;
}
.match-table td {
    padding: 10px 16px;
    font-size: 0.84rem;
    color: var(--text-secondary);
    border-bottom: 1px solid var(--border-subtle);
    white-space: nowrap;
}
.match-table tr:last-child td { border-bottom: none; }
.match-table tbody tr { cursor: pointer; transition: background 0.1s; }
.match-table tbody tr:hover td { background: var(--bg-row-hover-blue); }
.match-table tbody tr.row-selected td { background: var(--bg-row-selected); box-shadow: inset 3px 0 0 #3b82f6; }
.match-table tbody tr.row-high td:first-child { box-shadow: inset 3px 0 0 var(--color-high); }
.match-table tbody tr.row-medium td:first-child { box-shadow: inset 3px 0 0 var(--color-medium); }
.match-table tbody tr.row-low td:first-child { box-shadow: inset 3px 0 0 var(--color-low); }
.match-table tbody tr.row-unmatched td:first-child { box-shadow: inset 3px 0 0 var(--color-unmatched); }
.match-table tbody tr.row-selected td:first-child { box-shadow: inset 3px 0 0 #3b82f6; }

.match-table .cell-merchant { font-weight: 600; max-width: 180px; overflow: hidden; text-overflow: ellipsis; }
.match-table .cell-amount { font-variant-numeric: tabular-nums; font-weight: 500; }
.match-table .cell-receipt { max-width: 140px; overflow: hidden; text-overflow: ellipsis; color: var(--text-muted); font-size: 0.78rem; }

.detail-panel {
    width: 100%;
    min-width: 0;
    overflow-wrap: anywhere;
}
.detail-panel-header {
    padding: 16px var(--detail-rail-gutter);
    border-bottom: 1px solid var(--border-subtle);
}
.detail-panel-body {
    padding: 16px var(--detail-rail-gutter);
}
.receipt-preview-frame {
    width: 100%;
    position: relative;
    overflow: hidden;
    border-radius: 8px;
    border: 1px solid var(--border-default);
    background: var(--bg-surface);
}
.receipt-preview-viewport {
    position: absolute;
    inset: 0;
    overflow: hidden;
    touch-action: none;
    cursor: grab;
    user-select: none;
    -webkit-user-select: none;
}
.receipt-preview-viewport[data-panning] { cursor: grabbing; }
.receipt-preview-viewport > img {
    position: absolute;
    left: 50%;
    top: 50%;
    width: 100%;
    height: 100%;
    max-width: none;
    object-fit: contain;
    transform: translate(-50%, -50%);
    pointer-events: none;
}
.receipt-preview-tools {
    position: absolute;
    right: 6px;
    bottom: 6px;
    gap: 0;
    border-radius: 6px;
    border: 1px solid var(--border-default);
    background: var(--bg-card);
}
.detail-panel-actions {
    padding: 12px var(--detail-rail-gutter);
    border-top: 1px solid var(--border-subtle);
    background: var(--bg-surface);
}
.detail-panel .action-btn { padding: 8px 14px !important; }

.status-dot {
    width: 8px; height: 8px; border-radius: 50%; display: inline-block; flex-shrink: 0;
}
.status-dot-high { background: var(--color-high); }
.status-dot-medium { background: var(--color-medium); }
.status-dot-low { background: var(--color-low); }
.status-dot-unmatched { background: var(--color-unmatched); }

.nav-item {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 7px 14px;
    border-radius: 8px;
    color: #94a3b8;
    text-decoration: none;
    font-size: 0.8rem;
    font-weight: 500;
    transition: all 0.15s;
    cursor: pointer;
    margin: 1px 8px;
    white-space: nowrap;
    overflow: hidden;
}
.nav-item { color: #475569; }
.nav-item:hover { background: #f1f5f9; color: #1e293b; }
.nav-item.active { background: #3b82f6; color: white; }
html.ea-dark .nav-item { color: #94a3b8; }
html.ea-dark .nav-item:hover { background: #1e293b; color: #e2e8f0; }

/* Header light/dark */
.ea-header { background: #ffffff !important; border-bottom: 1px solid #e2e8f0 !important; }
.ea-header .header-title { color: #0f172a; }
.ea-header .header-menu-btn { color: #475569; }
html.ea-dark .ea-header { background: #0f172a !important; border-bottom: 1px solid rgba(255,255,255,0.07) !important; }
html.ea-dark .ea-header .header-title { color: #f1f5f9; }
html.ea-dark .ea-header .header-menu-btn { color: rgba(255,255,255,0.65); }

/* Theme switcher light/dark */
.ea-theme-toggle-btn { color: #475569; }
html.ea-dark .ea-theme-toggle-btn { color: rgba(255,255,255,0.65); }
.ea-theme-dropdown { background: #ffffff; border: 1px solid #e2e8f0; }
html.ea-dark .ea-theme-dropdown { background: #1e293b; border: 1px solid rgba(255,255,255,0.1); box-shadow: 0 8px 28px rgba(0,0,0,0.45); }
.ea-theme-menu-item { color: #334155; }
html.ea-dark .ea-theme-menu-item { color: #e2e8f0; }

/* Sidebar section titles light/dark */
.q-drawer .nav-section-title { color: #94a3b8; }
html.ea-dark .q-drawer .nav-section-title { color: #475569; }

/* Hamburger menu button — hidden on wide viewports */
.hamburger-btn { display: none !important; }
@media (max-width: 767px) {
    .hamburger-btn { display: inline-flex !important; }
}

.action-btn {
    border-radius: 10px !important;
    padding: 10px 24px !important;
    font-weight: 600 !important;
    text-transform: none !important;
    letter-spacing: 0 !important;
}

/* ---- Report header bar (sub-header) ---- */
.report-header-bar {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    width: 100%;
    gap: 12px;
    padding: 10px 28px;
    background: var(--bg-card);
    border-bottom: 1px solid var(--border-default);
    position: sticky;
    top: var(--app-header-height, 0px);
    z-index: 30; /* Keep report controls above the scrolling column headers and menus. */
}
.report-step-indicator {
    display: inline-flex;
    align-items: center;
    gap: 3px;
    font-size: 0.72rem;
    font-weight: 600;
    color: #cbd5e1;
    letter-spacing: 0.01em;
}
.report-step-indicator.step-complete { color: #16a34a; }
.report-step-indicator.step-partial  { color: #d97706; }
.report-step-indicator.step-pending  { color: #cbd5e1; }


.section-title {
    font-size: 1.5rem;
    font-weight: 700;
    color: var(--text-primary);
    margin-bottom: 8px;
}

.section-subtitle {
    font-size: 0.9rem;
    color: var(--text-muted);
    margin-bottom: 24px;
}

.data-table {
    width: 100%;
    border-collapse: separate;
    border-spacing: 0;
    background: var(--bg-card);
    border-radius: 12px;
    overflow: hidden;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08);
}
.data-table th {
    padding: 14px 20px;
    text-align: left;
    font-size: 0.75rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--text-muted);
    background: var(--bg-surface);
    border-bottom: 1px solid var(--border-default);
}
.data-table td {
    padding: 14px 20px;
    font-size: 0.875rem;
    color: var(--text-secondary);
    border-bottom: 1px solid var(--border-subtle);
}
.data-table tr:last-child td { border-bottom: none; }
.data-table tr:hover td { background: var(--bg-row-hover); }

.empty-state {
    text-align: center;
    padding: 80px 40px;
    color: var(--text-subtle);
}
.empty-state .icon { font-size: 3rem; margin-bottom: 16px; }
.empty-state .title { font-size: 1.1rem; font-weight: 600; color: var(--text-muted); margin-bottom: 8px; }
.empty-state .desc { font-size: 0.9rem; }

.sortable-header {
    cursor: pointer;
    user-select: none;
    display: inline-flex;
    align-items: center;
    gap: 2px;
    transition: color 0.15s, background 0.15s;
}
.sortable-header:hover { color: var(--text-body); background: var(--border-default); border-radius: 4px; }
.review-progress {
    height: 8px;
    border-radius: 4px;
    background: var(--border-default);
    overflow: hidden;
}
.review-progress-fill {
    height: 100%;
    border-radius: 4px;
    background: linear-gradient(90deg, #3b82f6, #2563eb);
    transition: width 0.3s;
}


.txn-checkbox { cursor: pointer; width: 18px; height: 18px; accent-color: #3b82f6; }

.txn-grid {
    display: grid;
    grid-template-columns: var(--ea-column-tracks, var(--ea-default-column-tracks));
    min-width: var(--ea-column-min-width, var(--ea-default-column-min-width));
}
.txn-grid.ea-column-head .sortable-header { padding-inline-end: 10px; overflow-wrap: anywhere; }
.data-table .txn-row-selected td { background: var(--bg-row-selected) !important; }

.report-inline-select .q-field__control { min-height: 28px !important; padding: 0 6px !important; }
.report-inline-select .q-field__native { font-size: 0.8rem !important; padding: 2px 0 !important; min-height: 28px !important; }
.report-inline-select .q-field__append { padding: 0 !important; }
.report-inline-select .q-field__control:before { border: none !important; }
.report-inline-select .q-field__control:after { border: none !important; }

/* ---- Activity panel ---- */

.activity-footer {
    --activity-accent: #1d4ed8;
    padding: 0;
    color: var(--text-primary);
    background: var(--bg-card);
    border-top: 1px solid var(--border-default);
    box-shadow: 0 -4px 18px rgba(15, 23, 42, 0.10);
}
html.ea-dark .activity-footer { --activity-accent: #93c5fd; }
.terminal-wrapper {
    container-type: inline-size;
    height: min(var(--activity-open-height, 280px), 70dvh);
    display: flex;
    flex-direction: column;
}
.terminal-collapsed { height: auto; }
.terminal-resize {
    flex: 0 0 10px;
    cursor: ns-resize;
    touch-action: none;
    user-select: none;
    position: relative;
}
.terminal-resize::after {
    content: "";
    position: absolute;
    left: 50%;
    top: 50%;
    transform: translate(-50%, -50%);
    width: 32px;
    height: 3px;
    border-radius: 4px;
    background: var(--border-default);
}
.terminal-resize:is(:hover, :active, :focus-visible)::after { background: var(--activity-accent); }
.terminal-header {
    display: flex;
    align-items: center;
    gap: 4px;
    flex: none;
    padding: 3px clamp(8px, 2cqw, 20px) 4px;
}
.terminal-disclosure, .terminal-action {
    align-items: center;
    border: 0;
    border-radius: 8px;
    background: transparent;
    color: var(--text-body);
    cursor: pointer;
    font: inherit;
}
.terminal-disclosure {
    display: flex;
    flex: 1;
    gap: 8px;
    min-width: 0;
    min-height: 36px;
    padding: 0 8px;
    font-size: 0.875rem;
    text-align: start;
}
.terminal-disclosure:hover, .terminal-action:hover:enabled { background: var(--bg-row-hover); }
.terminal-wrapper :focus-visible {
    outline: 2px solid var(--activity-accent);
    outline-offset: -2px;
}
.terminal-icon {
    border-radius: 8px;
    padding: 5px;
    background: var(--bg-row-selected);
    color: var(--activity-accent);
    font-size: 18px;
}
.terminal-title { color: var(--text-primary); font-weight: 650; }
.terminal-toggle { margin-inline-start: auto; font-size: 20px; color: var(--text-muted); }
.terminal-disclosure[aria-expanded="true"] .terminal-toggle { transform: rotate(180deg); }
.terminal-status, #terminal-badge-text {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}
.terminal-status { color: var(--text-muted); font-size: 0.78rem; }
.terminal-badge:not([hidden]) {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
    padding: 3px 8px;
    border-radius: 999px;
    background: var(--bg-row-selected);
    color: var(--activity-accent);
    font-size: 0.75rem;
    font-weight: 600;
}
.terminal-badge-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: currentColor;
    flex: none;
}
.terminal-actions:not([hidden]) { display: flex; align-items: center; gap: 2px; }
.terminal-action:not([hidden]) {
    display: inline-flex;
    justify-content: center;
    flex: none;
    gap: 6px;
    min-width: 32px;
    min-height: 34px;
    padding: 0 8px;
    white-space: nowrap;
    font-size: 0.78rem;
    font-weight: 600;
}
.terminal-action .material-icons { font-size: 17px; }
.terminal-action:disabled { opacity: 0.45; cursor: default; }
.terminal-stop { color: var(--badge-low-color); }
.terminal-jump { color: var(--activity-accent); }
.terminal-content {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    overscroll-behavior-y: contain;
    padding: 4px clamp(8px, 2cqw, 20px);
    border-top: 1px solid var(--border-default);
    background: var(--bg-surface);
    user-select: text;
}
.terminal-empty:not([hidden]) {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 4px;
    min-height: 100%;
    padding: 12px;
    color: var(--text-muted);
    font-size: 0.82rem;
    text-align: center;
}
.terminal-empty strong { color: var(--text-primary); font-size: 0.9rem; }
.terminal-empty-icon { color: var(--activity-accent); font-size: 24px; }
.terminal-line {
    display: grid;
    grid-template-columns: 4rem 7rem minmax(0, 1fr) auto;
    align-items: center;
    gap: 4px 8px;
    padding: 4px 8px;
    border-bottom: 1px solid var(--border-default);
    color: var(--text-body);
    font-size: 0.85rem;
    line-height: 1.45;
}
.terminal-line:last-child { border-bottom: 0; }
.terminal-line:hover, .terminal-line:focus-within { background: var(--bg-row-hover); }
.terminal-time { color: var(--text-muted); font-size: 0.75rem; font-variant-numeric: tabular-nums; }
.terminal-cat {
    justify-self: start;
    padding: 2px 8px;
    border-radius: 999px;
    background: var(--badge-unmatched-bg);
    color: var(--text-muted);
    font-weight: 600;
    font-size: 0.72rem;
}
.terminal-msg { overflow-wrap: anywhere; white-space: pre-wrap; }
.terminal-error .terminal-msg, .terminal-summary strong { font-weight: 600; color: var(--text-primary); }
.terminal-line:has(.terminal-summary) { align-items: start; padding-block: 8px; }
.terminal-line:has(.terminal-summary) .terminal-time { padding-top: 2px; }
.terminal-guidance, .terminal-summary details { font-weight: 400; color: var(--text-body); }
.terminal-summary summary {
    display: flex;
    align-items: center;
    gap: 7px;
    width: fit-content;
    cursor: pointer;
    color: var(--activity-accent);
    font-size: 0.8rem;
    font-weight: 500;
    padding: 3px 0;
}
.terminal-summary summary::-webkit-details-marker { display: none; }
.terminal-summary summary::before {
    content: "";
    width: 6px;
    height: 6px;
    margin-left: 2px;
    border: solid currentColor;
    border-width: 0 1.5px 1.5px 0;
    transform: rotate(-45deg);
}
.terminal-summary details[open] summary::before { transform: rotate(45deg); }
.terminal-summary summary:hover { text-decoration: underline; }
.terminal-original {
    margin: 2px 0 6px;
    padding: 8px 12px;
    border-left: 2px solid var(--border-default);
    background: var(--bg-page);
    font: 0.78rem/1.5 ui-monospace, monospace;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
}
.terminal-link { color: var(--activity-accent); text-decoration: underline; text-underline-offset: 2px; }
.terminal-action.terminal-copy { color: var(--text-muted); min-height: 30px; }
@media (hover: hover) {
    .terminal-line:not(:hover, :focus-within) .terminal-copy { opacity: 0; }
}
.terminal-success .terminal-cat {
    background: var(--badge-high-bg); color: var(--badge-high-color);
}
.terminal-warning .terminal-cat {
    background: var(--badge-medium-bg); color: var(--badge-medium-color);
}
.terminal-error .terminal-cat {
    background: var(--badge-low-bg); color: var(--badge-low-color);
}
@container (max-width: 560px) {
    .terminal-action-label { display: none; }
    .terminal-line { grid-template-columns: auto minmax(0, 1fr) auto; }
    .terminal-msg { grid-column: 1 / 3; grid-row: 2; }
    .terminal-copy { grid-column: 3; grid-row: 1 / 3; }
}

/* ---- Receipt and matching row activity ---- */

.row-activity { display: inline-grid; place-items: center; width: 1.125rem; }
.row-activity-idle { display: inline-flex; align-items: center; }
.row-activity[data-processing] .row-activity-idle,
.row-activity[data-waiting] .row-activity-idle,
.row-activity:not([data-processing]) .row-activity-busy,
.row-activity:not([data-waiting]) .row-activity-waiting { display: none; }
@keyframes row-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) {
    .receipt-scan-progress.is-scanning { animation: none; }
}

/* ---- Shared activity banner ---- */

.activity-banner {
    --activity-accent: #1d4ed8;
    background: var(--bg-surface);
    border: 1px solid var(--border-default);
    border-radius: 10px;
    color: var(--text-primary);
    margin-bottom: 8px;
    overflow: hidden;
}
html.ea-dark .activity-banner { --activity-accent: #93c5fd; }
.activity-banner-icon {
    padding: 7px;
    border-radius: 8px;
    background: var(--bg-row-selected);
    color: var(--activity-accent);
}
.activity-banner-detail {
    max-width: 100%;
    color: var(--text-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}
.activity-banner .q-btn {
    min-height: 32px;
    padding-inline: 8px;
    border-radius: 6px;
    font-size: 0.8125rem;
}
.activity-banner-open { color: var(--activity-accent); }
.activity-banner-open .q-icon { font-size: 1.2em; }
.activity-banner-cancel { color: var(--text-body); }
.activity-banner-progress {
    display: block;
    width: 100%;
    height: 4px;
    appearance: none;
    border: 0;
    background: var(--border-default);
}
.activity-banner-progress::-webkit-progress-bar { background: transparent; }
.activity-banner-progress::-webkit-progress-value { background: #3b82f6; }
.activity-banner-progress::-moz-progress-bar { background: #3b82f6; }
.activity-banner-progress:indeterminate {
    background: linear-gradient(90deg, transparent, #3b82f6, transparent)
        left / 35% 100% no-repeat var(--border-default);
    animation: activity-sweep 1.6s ease-in-out infinite alternate;
}
.activity-banner-progress:indeterminate::-moz-progress-bar { background: transparent; }
@keyframes activity-sweep { to { background-position: right; } }
@media (prefers-reduced-motion: reduce) {
    .activity-banner-progress:indeterminate { animation: none; }
}

/* ---- Dark mode: Quasar component overrides ---- */

html.ea-dark .q-page-container, html.ea-dark .q-page { background: var(--bg-page) !important; }

html.ea-dark .q-dialog .q-card { background: var(--bg-card) !important; color: var(--text-primary) !important; }
html.ea-dark .q-dialog .q-card .q-card__section { color: var(--text-primary) !important; }

html.ea-dark .q-field__control { background: var(--bg-surface) !important; }
html.ea-dark .q-field__control:before { border-color: var(--border-default) !important; }
html.ea-dark .q-field__native, html.ea-dark .q-field__input { color: var(--text-primary) !important; }
html.ea-dark .q-field__label { color: var(--text-muted) !important; }
html.ea-dark .q-select__dropdown-icon { color: var(--text-muted) !important; }

html.ea-dark .q-menu { background: var(--bg-card) !important; color: var(--text-primary) !important; }
html.ea-dark .q-item { color: var(--text-primary) !important; }
html.ea-dark .q-item:hover, html.ea-dark .q-item--active { background: var(--bg-row-hover) !important; }

html.ea-dark .bg-white { background-color: var(--bg-card) !important; }
html.ea-dark .bg-slate-50 { background-color: var(--bg-surface) !important; }
html.ea-dark .text-slate-900, html.ea-dark .text-slate-800 { color: var(--text-primary) !important; }
html.ea-dark .text-slate-700, html.ea-dark .text-slate-600 { color: var(--text-body) !important; }
html.ea-dark .text-slate-500 { color: var(--text-muted) !important; }
html.ea-dark .text-blue-600 { color: #60a5fa !important; }
html.ea-dark .shadow-sm { box-shadow: 0 1px 3px rgba(0,0,0,0.3) !important; }

html.ea-dark ::-webkit-scrollbar-track { background: var(--bg-surface); }
html.ea-dark ::-webkit-scrollbar-thumb { background: #475569; border-radius: 3px; }
html.ea-dark ::-webkit-scrollbar-thumb:hover { background: #64748b; }
"""


# ---------------------------------------------------------------------------
# Shared layout
# ---------------------------------------------------------------------------

def _badge_html(status: str, confidence: float = 0.0, *, label: str | None = None) -> str:
    cls = f"badge-{status}"
    if label is None:
        label = status.capitalize()
        if status != "unmatched" and confidence:
            label = f"{round(confidence * 100)}% {label}"
    return f'<span class="confidence-badge {cls}">{label}</span>'


def _matching_badge_html(txn: TransactionRow) -> str:
    if txn.receipt_unavailable:
        return _badge_html("low", label="Receipt unavailable")
    if txn.receipt_missing:
        return _badge_html("unmatched", label="Receipt marked missing")
    if txn.matched_receipt and txn.match_reason == "Manually matched by user.":
        return _badge_html("high", label="Manual")
    if txn.match_status == "not_scanned":
        return _badge_html("unmatched", label="Not scanned")
    return _badge_html(txn.match_status, txn.match_confidence)


def _suggestion_badge_html(score: int) -> str:
    level = confidence_level(score / 100)
    return _badge_html(level, label=f"{score}% {level.capitalize()}")


def _review_badge_html(item: MatchReviewItem) -> str:
    score = item.suggestion_score
    return _suggestion_badge_html(score) if score is not None else _matching_badge_html(item.transaction)


def _receipt_progress_icon(label: str, icon: str, *, active: bool = False, css: str = "") -> str:
    classes = "material-icons receipt-scan-progress" + (" is-scanning" if active else "") + f" {css}"
    return f'<span class="{classes}" role="img" aria-label="{escape(label)}" title="{escape(label)}">{icon}</span>'


def _row_activity_html(item_id: str, label: str, idle_html: str, *, waits_for_receipts: bool = False) -> str:
    waiting_html = (
        _receipt_progress_icon("Waiting for receipt scans", "schedule", css="row-activity-waiting")
        if waits_for_receipts else ""
    )
    waiting_attr = ' data-waits-for-receipts="true"' if waits_for_receipts else ""
    return (
        f'<span class="row-activity" data-processing-item="{escape(item_id)}"{waiting_attr}>'
        f'<span class="row-activity-idle">{idle_html}</span>'
        f'{_receipt_progress_icon(label, "sync", active=True, css="row-activity-busy")}'
        f'{waiting_html}</span>'
    )


def _table_selection_toolbar(
    name: str, clear: Callable[[], None],
) -> tuple[ui.element, ui.label, ui.row]:
    with ui.element("div").classes("w-full table-selection-slot"):
        with ui.element("div").classes("table-selection-toolbar table-selection-empty").props(
            f'role=group aria-label="{name}"'
        ) as bar:
            with ui.row().classes("items-center gap-1 flex-nowrap"):
                ui.button(icon="close", color=None, on_click=clear).props(
                    'flat dense round size=sm aria-label="Clear selection"'
                ).tooltip("Clear selection")
                count = ui.label("0 selected").classes(
                    "table-selection-count text-sm font-semibold tabular-nums"
                ).props("role=status")
            actions = ui.row().classes("items-center gap-1")
        ui.label("Select rows for bulk actions").classes("table-selection-hint self-center px-3 text-sm text-slate-500")
    return bar, count, actions


def _set_table_selection(toolbar: ui.element, label: ui.label, count: int) -> None:
    label.set_text(f"{count} selected")
    # Reserve the same space when the tools are hidden so the rows below stay in place.
    toolbar.classes(add="table-selection-empty" if not count else None, remove="table-selection-empty" if count else None)


def _sync_grid_selection(rows: dict[str, tuple[ui.element, ui.checkbox]], selected: set[str]) -> None:
    for lid, (row, checkbox) in rows.items():
        checked = lid in selected
        if checked != ("table-row-selected" in row.classes):
            row.classes(toggle="table-row-selected")
        checkbox.set_value(checked)


def _img_url(path: str) -> str:
    return f"/api/image?path={urllib.parse.quote(path, safe='')}"


def _pdf_thumb_url(path: str) -> str:
    return f"/api/pdf-thumb?path={urllib.parse.quote(path, safe='')}"


_PROJECT_URL = "https://github.com/elijah286/expense-automation"
_DOWNLOAD_SITE = "https://expense-automation-production-d3f7.up.railway.app/"
_CONTRIBUTION_PROMPT = f"""Help me contribute to Expense Automator: {_PROJECT_URL}

1. Use my signed-in GitHub account to fork the project (or reuse my existing fork). Clone my fork into a new local folder without overwriting existing work. If GitHub access needs setup, walk me through signing in without asking me to paste credentials.
2. Verify that origin points to my fork and upstream points to the original repository. Fetch upstream and follow the README to set up a local Python environment. Once I choose a change, create a feature branch from upstream/main.
3. Help me make a focused change and run the relevant tests with fictional data. Do not use real receipts, company data, or Oracle or OpenAI credentials.
4. Show me the diff and test results. After I approve, commit the change, push the branch to my fork, and open a pull request against elijah286/expense-automation:main. Describe what changed and how it was tested. Do not push directly to upstream."""


def _open_about_dialog():
    def _check_for_updates():
        dlg.close()
        _open_update_check_dialog()

    def _notify_prompt_copied(e: events.GenericEventArguments) -> None:
        if e.args is True:
            ui.notify("IDE prompt copied.", type="positive")
        else:
            ui.notify("Clipboard unavailable. Select and copy the prompt manually.", type="warning")

    with ui.dialog().props('aria-label="About Expense Automator"') as dlg, ui.card().classes(
        "w-full gap-0 rounded-xl p-0 flex-nowrap"
    ).style("width:560px;max-width:calc(100vw - 32px);max-height:calc(100dvh - 48px);overflow:hidden"):
        with ui.column().classes("w-full shrink-0 gap-1 px-6 pt-5 pb-3"):
            ui.label("About Expense Automator").classes("text-lg font-bold")
            ui.label("Written by Elijah Kerry.").classes("text-sm")
            with ui.row().classes("gap-x-4 gap-y-1 text-sm"):
                ui.link("Source code on GitHub", _PROJECT_URL, new_tab=True)
                ui.link("Download Expense Automator", _DOWNLOAD_SITE, new_tab=True)
        ui.separator()
        with ui.column().classes("w-full min-h-0 gap-0 overflow-y-auto px-2"):
            with ui.expansion(
                "How does it work?", caption="Data, privacy, and disclaimer",
                icon="info_outline", group="about", value=True,
            ).classes("w-full"), ui.column().classes("gap-2 px-4 pb-4 text-sm"):
                ui.label(
                    "The app uses a real browser to read card transactions from your organization's "
                    "Oracle portal and fill out expense reports. The app keeps its data on your "
                    "machine, with no central service collecting or storing your private data. "
                    "Saved Oracle credentials are stored in your system keychain. Update checks "
                    "contact GitHub."
                )
                ui.label(
                    "Oracle imports and on-device receipt processing do not send data to AI. "
                    "In OpenAI mode, OpenAI receives full "
                    "receipt images or PDFs for scans, including PDFs made from readable HTML receipt text. "
                    "It receives extracted receipt and transaction fields for "
                    "matching, and the Oracle expense-type options for categorizing charges. "
                    "Do not send confidential or sensitive data. Follow your organization's rules "
                    "about what you may share with OpenAI."
                )
                ui.label(
                    "This independent project is not supported or maintained by your organization. "
                    "It is provided as is, without warranty. Use it at your own risk and follow "
                    "your organization's policies."
                )
                ui.label(
                    "Optional usage reporting is off by default. If enabled in Settings, only estimated "
                    "minutes and a first-use flag go to the usage collector. No identifiers or expense "
                    "details are sent."
                )
                ui.link("Visit the Expense Automator website", _DOWNLOAD_SITE, new_tab=True)
            with ui.expansion(
                "How much does it cost to scan?", caption="Free app; OpenAI charges for API usage",
                icon="payments", group="about",
            ).classes("w-full"), ui.column().classes("gap-2 px-4 pb-4 text-sm"):
                ui.label(
                    "The app is free. With the default GPT-4.1 mini model, scanning a receipt photo "
                    "costs roughly $0.002 USD (about $0.20 for 100 similar scans). Local processing "
                    "has no API cost."
                )
                ui.label(
                    "This estimate assumes a 1024 x 1024 photo, roughly 1,000 prompt tokens, and "
                    "500 response tokens. Larger images, multi-page PDFs, rescans, AI matching, "
                    "and different models can change the total."
                )
                with ui.row().classes("gap-x-4 gap-y-1"):
                    ui.link("OpenAI API pricing", "https://openai.com/api/pricing/", new_tab=True)
                    ui.link("View actual usage", "https://platform.openai.com/usage", new_tab=True)
            with ui.expansion(
                "Have an idea or suggestion?", caption="Share feedback, ask a question, or report a bug",
                icon="forum", group="about",
            ).classes("w-full"), ui.column().classes("gap-2 px-4 pb-4 text-sm"):
                ui.label(
                    "Tell us what would make Expense Automator more useful. Ideas and questions "
                    "are welcome, whether or not you write code."
                )
                ui.label(
                    "GitHub posts are public. Use fictional examples instead of real receipts, "
                    "expense details, internal URLs, or credentials."
                )
                with ui.row().classes("gap-x-4 gap-y-1"):
                    ui.link("Join the discussion", f"{_PROJECT_URL}/discussions", new_tab=True)
                    ui.link("Report a bug", f"{_PROJECT_URL}/issues/new/choose", new_tab=True)
                    ui.link("Read the docs", f"{_PROJECT_URL}#readme", new_tab=True)
            with ui.expansion(
                "Want to contribute code?", caption="Set up a fork and prepare a pull request",
                icon="code", group="about",
            ).classes("w-full"), ui.column().classes("w-full gap-2 px-4 pb-4 text-sm"):
                ui.label(
                    "Small fixes, documentation, and features are welcome. Paste this prompt "
                    "into your IDE's coding assistant to fork the project, clone it locally, "
                    "and set up a pull request workflow."
                )
                ui.textarea("IDE setup prompt", value=_CONTRIBUTION_PROMPT).props(
                    "outlined readonly rows=5"
                ).classes("w-full")
                with ui.row().classes("items-center gap-x-4 gap-y-1"):
                    ui.button("Copy IDE prompt", icon="content_copy").props(
                        "outline no-caps"
                    ).on(
                        "click",
                        _notify_prompt_copied,
                        js_handler=f"""() => {{
                            if (!navigator.clipboard?.writeText) {{
                                emit(false);
                                return;
                            }}
                            navigator.clipboard.writeText({json.dumps(_CONTRIBUTION_PROMPT)})
                                .then(() => emit(true), () => emit(false));
                        }}""",
                    )
                    ui.link(
                        "Read the contributor guide",
                        f"{_PROJECT_URL}/blob/main/CONTRIBUTING.md",
                        new_tab=True,
                    )
        ui.separator()
        with ui.row().classes("w-full shrink-0 justify-end gap-2 px-6 py-4"):
            ui.button("Close", on_click=dlg.close).props("flat no-caps")
            ui.button("Check for Updates", on_click=_check_for_updates).props(
                "unelevated no-caps"
            )
    dlg.on("hide", dlg.delete, args=[])
    dlg.open()


def shared_header(nav_drawer=None, *, report_id: str = "") -> Callable[[dict[str, Any], str], None]:
    def open_active_work():
        target = activity_log.get_state()["active_target"]
        if target and target != _activity_target(ui.context.client.page.path, report_id):
            ui.navigate.to(target + ("&" if "?" in target else "?") + "terminal=open")
        else:
            ui.run_javascript("window.__termExpand?.();")

    def cancel_active_work() -> None:
        state = activity_log.get_state()
        if state["active_task"] and not state["cancel_requested"]:
            _request_task_cancel()
            cancel_button.disable()

    with ui.header().classes("items-center px-4 ea-header").style(
        "box-shadow: none"
    ):
        with ui.row().classes("items-center gap-3 w-full"):
            if nav_drawer is not None:
                ui.button(
                    icon="menu", on_click=nav_drawer.toggle
                ).props("flat dense round").classes("hamburger-btn header-menu-btn")
            ui.icon("receipt_long").classes("text-2xl").style("color: #3b82f6")
            ui.button("Expense Automator", on_click=_open_about_dialog).props(
                'flat dense no-caps aria-haspopup="dialog"'
            ).classes("text-lg font-bold tracking-tight header-title app-about-trigger")
            ui.html(_THEME_SWITCHER_HTML).style("margin-left: auto")
        with ui.column().classes("activity-banner w-full gap-0").props(
            'role=region aria-label="Background activity"'
        ) as banner:
            with ui.row().classes("w-full items-center gap-x-4 gap-y-2 px-3 py-2"):
                with ui.row().classes("min-w-0 items-center flex-nowrap gap-3").style("flex:1 1 240px"):
                    ui.icon("sync", size="18px").classes("activity-banner-icon shrink-0").props("aria-hidden=true")
                    with ui.column().classes("min-w-0 flex-1 gap-0").props("role=status"):
                        with ui.row().classes("items-baseline gap-x-2 gap-y-0"):
                            task_title = ui.label("").classes("text-sm font-semibold")
                            local_tag = ui.label("Local Qwen").classes("activity-banner-detail text-xs")
                        task_detail = ui.label("").classes("activity-banner-detail text-xs")
                with ui.row().classes("ml-auto items-center flex-nowrap gap-1"):
                    ui.button("View activity", icon="timeline", on_click=open_active_work, color=None).props(
                        "flat dense no-caps"
                    ).classes("activity-banner-open")
                    cancel_button = ui.button("Cancel", on_click=cancel_active_work, color=None).props(
                        "flat dense no-caps"
                    ).classes("activity-banner-cancel")
            progress_bar = ui.element("progress").classes("activity-banner-progress").props(
                'max=100 aria-label="Operation progress"'
            )
        banner.set_visibility(False)

    def update_activity(state: dict[str, Any], progress_text: str) -> None:
        active = state["active_task"]
        banner.set_visibility(bool(active))
        if not active:
            return
        stopping = state["cancel_requested"]
        local = state["local_model"]
        task_title.set_text(active)
        local_tag.set_visibility(local)
        cancel_button.set_enabled(not stopping)
        if stopping:
            detail = "Stopping Qwen and freeing resources..." if local else "Stopping operation..."
        else:
            detail = progress_text or state["active_status"] or "Starting..."
        task_detail.set_text(detail)
        progress = state["progress"]
        if progress is None:
            progress_bar.props(remove="value")
        else:
            progress_bar.props(f"value={progress * 100:g}")

    return update_activity


def shared_nav(active: str, report_id: str = ""):
    """Fixed left sidebar with compact nav items.

    Returns the drawer element so the header hamburger button can toggle it.
    Quasar's breakpoint prop auto-hides the drawer on narrow viewports.
    """
    _REPORT_NAV_PAGES = {"documents", "transactions", "cash", "mileage", "matching", "submit"}
    drawer = ui.left_drawer(fixed=True, bordered=False, bottom_corner=True).classes(
        ""
    ).props('width=170 :breakpoint=768')
    with drawer:
        ui.html(
            '<div class="nav-section-title" style="font-size:0.6rem;font-weight:600;'
            'letter-spacing:0.1em;padding:10px 14px 4px">'
            'WORKFLOW</div>'
        )
        items = [
            ("/", "space_dashboard", "Dashboard"),
            ("/documents", "description", "Documents"),
            ("/transactions", "receipt_long", "Transactions"),
            ("/cash", "payments", "Cash"),
            ("/mileage", "directions_car", "Mileage"),
            ("/matching", "compare_arrows", "Matching"),
            ("/submit", "send", "Submit"),
            ("/history", "history", "History"),
        ]
        for href, icon, label in items:
            is_active = label.lower() == active.lower()
            cls = "nav-item active" if is_active else "nav-item"
            nav_href = href
            if report_id and href.lstrip("/") in _REPORT_NAV_PAGES:
                nav_href = f"{href}?report={report_id}"
            with ui.link(target=nav_href).classes("no-underline"):
                ui.html(
                    f'<div class="{cls}">'
                    f'<span class="material-icons" style="font-size:1.05rem;flex-shrink:0">{icon}</span>'
                    f'<span>{label}</span></div>'
                )

        ui.element("div").style("flex:1")

        ui.html(
            '<div class="nav-section-title" style="font-size:0.6rem;font-weight:600;'
            'letter-spacing:0.1em;padding:10px 14px 4px">'
            'SETTINGS</div>'
        )
        settings_items = [
            ("/settings", "settings", "Settings"),
        ]
        for href, icon, label in settings_items:
            is_active = label.lower() == active.lower()
            cls = "nav-item active" if is_active else "nav-item"
            with ui.link(target=href).classes("no-underline"):
                ui.html(
                    f'<div class="{cls}">'
                    f'<span class="material-icons" style="font-size:1.05rem;flex-shrink:0">{icon}</span>'
                    f'<span>{label}</span></div>'
                )

        with ui.element("div").style(
            "padding:8px 14px 12px;font-size:0.65rem;cursor:pointer;"
            "display:flex;align-items:center;gap:4px"
        ).classes("nav-section-title").on("click", lambda: _open_update_check_dialog()):
            ui.icon("info_outline").style("font-size:0.8rem")
            ui.label(f"v{_VERSION}")
    return drawer


def _parse_date_sort_key(d: str) -> str:
    """Return an ISO-style string for date comparison. Falls back to original."""
    if not d:
        return ""
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%b %d, %Y"):
        try:
            return datetime.strptime(d.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return d


_AMOUNT_RE = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?")

def _safe_amount_float(s: str) -> float:
    """Parse an amount string to float for sorting, handling commas, currency codes, etc."""
    if not s:
        return 0.0
    m = _AMOUNT_RE.search(s)
    if not m:
        return 0.0
    try:
        return float(m.group().replace(",", ""))
    except (ValueError, TypeError):
        return 0.0


def _sort_arrow(sort_col: str | None, sort_asc: bool, col: str) -> str:
    if sort_col != col:
        return ""
    return " \u25b2" if sort_asc else " \u25bc"


def _detail_row(label: str, value: str):
    with ui.element("tr"):
        with ui.element("td").classes("doc-detail-label"):
            ui.label(label)
        with ui.element("td").classes("doc-detail-value"):
            ui.label(value)


def _report_header_options(
    groups: list[ExpenseReportGroup], rows: list[TransactionRow],
) -> dict[str, str]:
    counts = Counter(row.report_id for row in rows)
    options = {"": "All (no filter)", UNCATEGORIZED_REPORT_ID: f"Uncategorized ({counts['']} items)"}
    for g in sorted(groups, key=lambda g: g.name):
        options[g.id] = f"{g.name} ({counts[g.id]} items)"
    return options


def report_header_bar(active_page: str, report_id: str = "") -> ui.select:
    """Compact report-selector bar with step status indicators.

    Shown on Transactions, Matching, and Submit pages. Returns the selector.
    Navigates to the same page with ?report=<id> on selection change.
    """
    groups = svc.get_expense_report_groups()
    report_options = _report_header_options(groups, svc.get_transactions(include_manual=active_page == "matching"))

    with ui.element("div").classes("report-header-bar"):
        ui.label("Report").style(
            "font-size:0.8rem;font-weight:700;color:var(--text-muted);white-space:nowrap"
        )
        report_select = ui.select(
            options=report_options,
            value=report_id if report_id in report_options else "",
            on_change=lambda e: ui.navigate.to(
                f"/{active_page}?report={e.value}" if e.value else f"/{active_page}"
            ),
        ).props("outlined dense").style("min-width:260px")

        def _new_report():
            with ui.dialog() as dlg, ui.card().style(
                "min-width:380px;border-radius:16px;padding:28px"
            ):
                ui.label("New Report").classes("text-lg font-bold text-slate-800 mb-2")
                ui.label("Give this report a name.").classes(
                    "text-sm text-slate-500 mb-4"
                )
                name_input = ui.input(
                    label="Report name", placeholder="e.g. March Travel"
                ).props("outlined dense").classes("w-full mb-4")

                with ui.row().classes("justify-end gap-3"):
                    ui.button("Cancel", on_click=dlg.close).props("flat no-caps")

                    def _do_create():
                        name = (name_input.value or "").strip()
                        if not name:
                            ui.notify("Enter a name", type="warning")
                            return
                        g = svc.create_expense_report_group(name)
                        dlg.close()
                        ui.notify(f'Created "{name}"', type="positive")
                        ui.navigate.to(f"/{active_page}?report={g.id}")

                    ui.button("Create", on_click=_do_create).props(
                        "color=primary no-caps unelevated"
                    )
            dlg.open()

        ui.button("+ New", on_click=_new_report).props(
            "flat dense no-caps size=sm"
        ).style("font-weight:600;color:#3b82f6")

        def _manage_reports():
            with ui.dialog() as dlg, ui.card().style(
                "min-width:460px;max-width:560px;border-radius:16px;padding:28px"
            ):
                ui.label("Manage Reports").classes("text-lg font-bold text-slate-800 mb-4")
                current_groups = svc.get_expense_report_groups()
                if not current_groups:
                    ui.label("No reports yet. Use \"+ New\" to create one.").classes(
                        "text-sm text-slate-500"
                    )
                else:
                    for grp in sorted(current_groups, key=lambda g: g.name):
                        n = len(grp.line_ids)
                        with ui.row().classes("items-center w-full gap-2").style(
                            "padding:8px 4px;border-bottom:1px solid #e2e8f0"
                        ):
                            ui.label(grp.name).classes("text-sm font-medium").style("flex:1")
                            ui.label(f"{n} item{'s' if n != 1 else ''}").classes(
                                "text-xs text-slate-400"
                            )

                            def _make_rename(g=grp):
                                def _rename():
                                    dlg.close()
                                    with ui.dialog() as rdlg, ui.card().style(
                                        "min-width:380px;border-radius:16px;padding:28px"
                                    ):
                                        ui.label("Rename Report").classes(
                                            "text-lg font-bold text-slate-800 mb-4"
                                        )
                                        name_input = ui.input(
                                            label="Report name", value=g.name
                                        ).props("outlined dense").classes("w-full mb-4")
                                        with ui.row().classes("justify-end gap-3"):
                                            ui.button("Cancel", on_click=rdlg.close).props(
                                                "flat no-caps"
                                            )

                                            def _do_rename():
                                                name = (name_input.value or "").strip()
                                                if not name:
                                                    ui.notify("Enter a name", type="warning")
                                                    return
                                                svc.rename_expense_report_group(g.id, name)
                                                rdlg.close()
                                                ui.notify(f"Renamed to: {name}", type="positive")
                                                ui.navigate.to(f"/{active_page}?report={report_id}" if report_id else f"/{active_page}")

                                            ui.button("Rename", on_click=_do_rename).props(
                                                "color=primary no-caps unelevated"
                                            )
                                    rdlg.open()
                                return _rename

                            def _make_delete(g=grp):
                                def _delete():
                                    dlg.close()
                                    with ui.dialog() as ddlg, ui.card().style(
                                        "min-width:380px;border-radius:16px;padding:28px"
                                    ):
                                        ui.label("Delete Report").classes(
                                            "text-lg font-bold text-slate-800 mb-2"
                                        )
                                        cnt = len(g.line_ids)
                                        ui.label(
                                            f'Delete "{g.name}"? '
                                            f"{'Its ' if cnt else 'No '}"
                                            f"{cnt} transaction{'s' if cnt != 1 else ''} "
                                            f"will become unassigned."
                                        ).classes("text-sm text-slate-600 mb-6")
                                        with ui.row().classes("justify-end gap-3"):
                                            ui.button("Cancel", on_click=ddlg.close).props(
                                                "flat no-caps"
                                            )

                                            def _do_delete():
                                                svc.delete_expense_report_group(g.id)
                                                ddlg.close()
                                                ui.notify(f"Deleted: {g.name}", type="positive")
                                                nav = f"/{active_page}"
                                                if report_id and report_id != g.id:
                                                    nav += f"?report={report_id}"
                                                ui.navigate.to(nav)

                                            ui.button("Delete", icon="delete", on_click=_do_delete).props(
                                                "color=negative no-caps unelevated"
                                            )
                                    ddlg.open()
                                return _delete

                            ui.button(icon="edit", on_click=_make_rename()).props(
                                "flat dense round size=sm"
                            ).tooltip("Rename")
                            ui.button(icon="delete_outline", on_click=_make_delete()).props(
                                "flat dense round size=sm color=negative"
                            ).tooltip("Delete")

                with ui.row().classes("justify-end mt-4"):
                    ui.button("Close", on_click=dlg.close).props("flat no-caps")
            dlg.open()

        ui.button("Manage", on_click=_manage_reports).props(
            "flat dense no-caps size=sm"
        ).style("font-weight:500;color:var(--text-muted)")

        ui.element("div").style("flex:1")

        if report_id and any(g.id == report_id for g in groups):
            r = svc.get_report_readiness(report_id)
            total = r.total_lines or 1
            steps = [
                ("Docs",   r.with_receipt + r.receipt_missing_marked, total),
                ("Trans",  r.total_lines, total),
                ("Match",  r.matched, total),
                ("Submit", 1 if r.submission_status == "Submitted" else 0, 1),
            ]
            for label, current, step_total in steps:
                if step_total > 0 and current >= step_total:
                    cls = "step-complete"
                    icon_name = "check_circle"
                elif current > 0:
                    cls = "step-partial"
                    icon_name = "radio_button_checked"
                else:
                    cls = "step-pending"
                    icon_name = "radio_button_unchecked"
                with ui.element("div").classes(f"report-step-indicator {cls}"):
                    ui.icon(icon_name).style("font-size:0.95rem")
                    ui.label(label)
    return report_select


_REPORT_PAGES = {"Transactions", "Matching", "Submit"}


def _setup_required_overlay():
    """Full-page dialog directing user to Settings when credentials are missing."""
    if svc.credentials_ready():
        return

    missing = svc.missing_credentials()

    with ui.dialog() as setup_dlg, ui.card().style(
        "width:min(560px,calc(100vw - 48px));max-width:560px;"
        "border-radius:20px;padding:36px 40px;"
        "box-shadow:0 25px 50px rgba(0,0,0,0.25);"
    ):
        with ui.column().classes("w-full gap-0 items-stretch"):
            with ui.row().classes("w-full justify-center mb-3"):
                with ui.element("div").style(
                    "width:56px;height:56px;border-radius:14px;"
                    "background:linear-gradient(135deg,#3b82f6,#8b5cf6);"
                    "display:flex;align-items:center;justify-content:center;"
                ):
                    ui.icon("settings").style("color:#fff;font-size:28px")

            ui.label("Setup required").classes(
                "text-h5 font-bold w-full text-center"
            ).style("color:var(--text-primary);letter-spacing:-0.02em")

            ui.html(
                """
                <div style="text-align:left;color:var(--text-body);font-size:0.9rem;
                    line-height:1.5;width:100%;margin:12px 0 16px 0">
                  <ul style="margin:0;padding-left:1.2rem">
                    <li style="margin:0 0 6px 0">Matches receipts to lines and fills your Oracle report using your browser.</li>
                    <li style="margin:0 0 6px 0">Optionally save Oracle sign-in in your <b>system keychain</b> in Settings. MFA still happens in the browser.</li>
                    <li style="margin:0 0 6px 0">The app stores its own data on this computer.</li>
                    <li style="margin:0">On-device receipt processing stays local. In OpenAI mode, only share data your organization allows you to send.</li>
                  </ul>
                </div>
                """
            )

            ui.label(
                "Still needed: " + ", ".join(missing)
            ).classes("text-sm font-semibold w-full text-center").style(
                "color:var(--text-muted);margin-bottom:16px"
            )

            with ui.row().classes("w-full justify-center gap-3"):
                ui.button(
                    "Open Settings",
                    icon="settings",
                    on_click=lambda: ui.navigate.to("/settings"),
                ).props("no-caps unelevated color=primary size=lg").classes("action-btn")

    setup_dlg.props('persistent')
    setup_dlg.open()


_DARK_MODE_JS = """<script>
(function () {
    var PREF_KEY = 'ea-theme';
    var mq = window.matchMedia('(prefers-color-scheme: dark)');

    function getSystemDark() { return mq.matches; }
    function getPref() { return localStorage.getItem(PREF_KEY) || 'system'; }

    function applyDocumentTheme(pref) {
        var dark = pref === 'dark' || (pref === 'system' && getSystemDark());
        document.documentElement.classList.toggle('ea-dark', dark);
        return dark;
    }

    // Sidebar navigation loads a new document; theme its canvas before Quasar mounts.
    applyDocumentTheme(getPref());

    function applyTheme(pref) {
        var dark = applyDocumentTheme(pref);
        if (window.Quasar && window.Quasar.Dark) {
            window.Quasar.Dark.set(dark);
        }
        var icon = document.getElementById('ea-theme-icon');
        if (icon) {
            icon.textContent = pref === 'light' ? 'light_mode' : pref === 'dark' ? 'dark_mode' : 'contrast';
        }
        ['light', 'dark', 'system'].forEach(function (t) {
            var el = document.getElementById('ea-theme-check-' + t);
            if (el) el.style.opacity = t === pref ? '1' : '0';
        });
    }

    function setTheme(pref) {
        localStorage.setItem(PREF_KEY, pref);
        applyTheme(pref);
        var menu = document.getElementById('ea-theme-menu');
        if (menu) menu.style.display = 'none';
    }

    function bindUI() {
        var wrap = document.getElementById('ea-theme-btn');
        var menu = document.getElementById('ea-theme-menu');
        var toggler = wrap && wrap.querySelector('button');
        if (!wrap || !menu || !toggler) return false;

        toggler.addEventListener('click', function (e) {
            e.stopPropagation();
            menu.style.display = menu.style.display === 'block' ? 'none' : 'block';
        });
        toggler.addEventListener('mouseenter', function () {
            var isDark = document.body.classList.contains('body--dark');
            toggler.style.background = isDark ? 'rgba(255,255,255,0.1)' : 'rgba(0,0,0,0.06)';
        });
        toggler.addEventListener('mouseleave', function () {
            toggler.style.background = 'transparent';
        });

        ['light', 'dark', 'system'].forEach(function (t) {
            var item = document.getElementById('ea-theme-item-' + t);
            if (!item) return;
            item.addEventListener('click', function () { setTheme(t); });
            item.addEventListener('mouseenter', function () {
                var isDark = document.body.classList.contains('body--dark');
                item.style.background = isDark ? 'rgba(255,255,255,0.08)' : 'rgba(0,0,0,0.04)';
            });
            item.addEventListener('mouseleave', function () { item.style.background = 'transparent'; });
        });

        document.addEventListener('click', function (e) {
            if (!wrap.contains(e.target)) menu.style.display = 'none';
        });
        return true;
    }

    mq.addEventListener('change', function () {
        if (getPref() === 'system') applyTheme('system');
    });

    var attempts = 0;
    function init() {
        if (window.Quasar && window.Quasar.Dark) {
            applyTheme(getPref());
            if (!bindUI() && attempts < 40) {
                attempts++;
                setTimeout(init, 100);
            }
        } else if (attempts++ < 60) {
            setTimeout(init, 100);
        }
    }
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
</script>"""

_THEME_SWITCHER_HTML = """
<div id="ea-theme-btn" style="position:relative">
  <button
    title="Switch theme"
    class="ea-theme-toggle-btn"
    style="background:transparent;border:none;cursor:pointer;width:36px;height:36px;border-radius:8px;display:flex;align-items:center;justify-content:center;transition:background 0.15s,color 0.15s"
  >
    <span id="ea-theme-icon" class="material-icons" style="font-size:20px">contrast</span>
  </button>
  <div id="ea-theme-menu" class="ea-theme-dropdown" style="display:none;position:absolute;right:0;top:calc(100% + 6px);border-radius:10px;padding:4px;min-width:148px;box-shadow:0 8px 28px rgba(0,0,0,0.15);z-index:9999">
    <div id="ea-theme-item-light"
      class="ea-theme-menu-item"
      style="display:flex;align-items:center;gap:9px;padding:8px 10px;border-radius:7px;cursor:pointer;font-size:13.5px;font-family:inherit">
      <span class="material-icons" style="font-size:16px;color:#fbbf24">light_mode</span>
      <span>Light</span>
      <span id="ea-theme-check-light" class="material-icons" style="font-size:14px;margin-left:auto;color:#3b82f6;opacity:0">check</span>
    </div>
    <div id="ea-theme-item-dark"
      class="ea-theme-menu-item"
      style="display:flex;align-items:center;gap:9px;padding:8px 10px;border-radius:7px;cursor:pointer;font-size:13.5px;font-family:inherit">
      <span class="material-icons" style="font-size:16px;color:#818cf8">dark_mode</span>
      <span>Dark</span>
      <span id="ea-theme-check-dark" class="material-icons" style="font-size:14px;margin-left:auto;color:#3b82f6;opacity:0">check</span>
    </div>
    <div id="ea-theme-item-system"
      class="ea-theme-menu-item"
      style="display:flex;align-items:center;gap:9px;padding:8px 10px;border-radius:7px;cursor:pointer;font-size:13.5px;font-family:inherit">
      <span class="material-icons" style="font-size:16px;color:#94a3b8">contrast</span>
      <span>System</span>
      <span id="ea-theme-check-system" class="material-icons" style="font-size:14px;margin-left:auto;color:#3b82f6;opacity:0">check</span>
    </div>
  </div>
</div>
"""


_PAGE_LAYOUT_JS = """
(() => {
    // This runs over the live NiceGUI connection, independently of the theme menu.
    document.documentElement.classList.add("ea-view-ready");
    if (history.state?.eaRetried) {
        const {eaRetried, ...state} = history.state;
        history.replaceState(state, "");
    }
    const header = document.querySelector(".ea-header");
    const reportHeader = document.querySelector(".report-header-bar");
    const footer = document.querySelector(".activity-footer");
    const height = element => element?.getBoundingClientRect().height ?? 0;
    const style = document.documentElement.style;

    function syncLayout() {
        const headerHeight = height(header);
        style.setProperty("--app-header-height", `${headerHeight}px`);
        style.setProperty("--table-sticky-top", `${headerHeight + height(reportHeader)}px`);
        style.setProperty("--activity-panel-height", `${height(footer)}px`);
    }

    const observer = new ResizeObserver(() => requestAnimationFrame(syncLayout));
    for (const element of [header, reportHeader, footer]) {
        if (element) observer.observe(element);
    }
    syncLayout();
})();
"""


def page_frame(active: str, report_id: str = "") -> ui.select | None:
    _schedule_keychain_consent_if_needed()
    ui.add_head_html(BROWSER_STORAGE + _DARK_MODE_JS)
    ui.add_head_html(f"<style>{CUSTOM_CSS}</style>{KEYCHAIN_STYLE}")
    ui.add_head_html(TABLE_COLUMNS_HEAD)
    ui.add_head_html(_GOOGLE_FONTS_HTML)
    ui.add_head_html(_receipt_import_html(report_id))
    ui.add_body_html(view_loading(active))
    nav_drawer = shared_nav(active, report_id)
    _build_terminal(shared_header(nav_drawer, report_id=report_id))
    report_select = report_header_bar(active.lower(), report_id) if active in _REPORT_PAGES else None
    ui.run_javascript(_PAGE_LAYOUT_JS)
    if active not in {"Dashboard", "Settings", "History", "Documents"} and not svc.credentials_ready():
        ui.navigate.to("/settings")
    return report_select


_DETAIL_RAIL_JS = """
(() => {
    const workspace = getHtmlElement(__WORKSPACE_ID__);
    const rail = workspace.querySelector(".detail-side-drawer");
    const grip = rail.querySelector(".detail-rail-resize");
    const widthButton = rail.querySelector(".detail-rail-width-button");
    const style = getComputedStyle(workspace);
    const minWidth = parseFloat(style.getPropertyValue("--detail-rail-min"));
    const listMin = parseFloat(style.getPropertyValue("--detail-list-min"));
    const maxWidth = () => Math.max(minWidth, workspace.clientWidth - listMin);
    const overlay = () => getComputedStyle(grip).display === "none";
    let restoreWidth;
    let wasOpen = false;

    grip.setAttribute("aria-controls", rail.id);
    grip.setAttribute("aria-valuemin", minWidth);

    function updateWidth() {
        if (overlay() || !rail.offsetWidth) return;
        const width = rail.offsetWidth;
        grip.setAttribute("aria-valuemax", maxWidth());
        grip.setAttribute("aria-valuenow", width);
        if (widthButton) widthButton.disabled = restoreWidth === undefined && width >= Math.min(820, maxWidth());
    }

    function syncLayout() {
        const open = rail.getClientRects().length > 0;
        if (overlay() && open && !wasOpen && !rail.contains(document.activeElement)) {
            rail.querySelector(".detail-rail-title").focus({preventScroll: true});
        } else if (overlay() && !open && wasOpen &&
                   (document.activeElement === document.body || rail.contains(document.activeElement))) {
            workspace.querySelector(".page-container .data-table-scroll")?.focus({preventScroll: true});
        }
        wasOpen = open;
        updateWidth();
    }

    function setWidth(width) {
        const value = Math.max(minWidth, Math.min(maxWidth(), width));
        rail.style.setProperty("--detail-rail-width", `${value}px`);
        if (widthButton) {
            const expanded = restoreWidth !== undefined;
            const label = expanded ? "Narrow panel" : "Widen panel";
            rail.classList.toggle("detail-rail-expanded", expanded);
            widthButton.setAttribute("aria-label", label);
            widthButton.title = label;
        }
        updateWidth();
    }

    let startX, startWidth;
    grip.addEventListener("pointerdown", event => {
        if (!event.isPrimary || event.button !== 0) return;
        event.preventDefault();
        grip.focus({preventScroll: true});
        grip.setPointerCapture(event.pointerId);
        startX = event.clientX;
        startWidth = rail.offsetWidth;
    });
    grip.addEventListener("pointermove", event => {
        if (!grip.hasPointerCapture(event.pointerId)) return;
        restoreWidth = undefined;
        setWidth(startWidth + startX - event.clientX);
    });
    grip.addEventListener("keydown", event => {
        const widths = {
            ArrowLeft: rail.offsetWidth + 24, ArrowRight: rail.offsetWidth - 24,
            Home: minWidth, End: maxWidth(),
        };
        if (!Object.hasOwn(widths, event.key)) return;
        event.preventDefault();
        event.stopPropagation();
        restoreWidth = undefined;
        setWidth(widths[event.key]);
    });
    widthButton?.addEventListener("click", () => {
        const width = restoreWidth ?? 820;
        restoreWidth = restoreWidth === undefined ? rail.offsetWidth : undefined;
        setWidth(width);
    });

    const resizeObserver = new ResizeObserver(() => requestAnimationFrame(syncLayout));
    resizeObserver.observe(workspace);
    new MutationObserver(syncLayout).observe(rail, {attributes: true, attributeFilter: ["class"]});
    syncLayout();
})();
"""


def _detail_rail(
    title: str, *, on_close: Callable[[], None], can_widen: bool = False,
) -> tuple[ui.element, ui.element, ui.element]:
    with ui.element("div").classes("detail-workspace-shell"), ui.element("div").classes(
        "detail-workspace"
    ) as workspace:
        with ui.element("aside").classes("detail-side-drawer").props(f'aria-label="{escape(title)}"') as rail:
            ui.element("div").classes("detail-rail-resize").props(
                'role=separator tabindex=0 aria-orientation=vertical aria-label="Resize detail panel"'
            )
            with ui.element("header").classes("detail-rail-toolbar"):
                ui.html(escape(title), tag="h2").classes("detail-rail-title").props("tabindex=-1")
                with ui.row().classes("items-center gap-1 flex-nowrap"):
                    if can_widen:
                        with ui.button(color=None).props(
                            'flat dense round aria-label="Widen panel" title="Widen panel"'
                        ).classes("detail-rail-width-button"):
                            ui.icon("open_in_full").classes("detail-rail-expand").props("aria-hidden=true")
                            ui.icon("close_fullscreen").classes("detail-rail-contract").props("aria-hidden=true")
                    ui.button(icon="close", color=None, on_click=on_close).props(
                        'flat dense round aria-label="Close panel" title="Close panel"'
                    )
            content = ui.element("div").classes("detail-rail-scroll").props("tabindex=0")
        rail.set_visibility(False)
        page = ui.element("div").classes("page-container")
    ui.run_javascript(_DETAIL_RAIL_JS.replace("__WORKSPACE_ID__", str(workspace.id)))
    return page, rail, content


def _open_update_check_dialog():
    """Opens a dialog that checks for updates and offers upgrade option."""
    from web.updater import check_for_update, release_note_bullets

    global _update_info, _update_checked

    with ui.dialog() as dlg, ui.card().style(
        "min-width:420px;max-width:520px;border-radius:14px;padding:24px 28px"
    ):
        with ui.row().classes("items-center gap-3 w-full mb-3"):
            ui.icon("system_update").classes("text-blue-500").style("font-size:1.4rem")
            ui.label("Software Update").classes("text-lg font-bold")

        status_label = ui.label("Checking for updates\u2026").style(
            "font-size:0.9rem;color:#64748b"
        )
        spinner = ui.spinner(size="sm").classes("mt-1")

        result_container = ui.element("div").style("display:none")

        progress_container = ui.element("div").style("display:none")
        with progress_container:
            progress_label = ui.label("Downloading update\u2026").style(
                "font-size:0.85rem;color:#64748b;margin-bottom:6px"
            )
            progress_bar = ui.linear_progress(value=0, show_value=False).props(
                "color=primary"
            ).style("width:100%")

        btn_row = ui.row().classes("items-center justify-end gap-2 w-full mt-3")
        with btn_row:
            close_btn = ui.button("Close", on_click=dlg.close).props("flat no-caps")
            check_again_btn = ui.button(
                "Check Again", icon="refresh", on_click=lambda: _start_check()
            ).props("flat no-caps")
            check_again_btn.visible = False

            # Pre-create action buttons (hidden until check result arrives)
            _update_state: dict[str, Any] = {
                "asset_url": "",
                "dl_progress": -1.0,       # -1 = not started
                "dl_done_path": None,       # path when download completes
                "dl_error": None,           # error message if failed
                "applying": False,
                "apply_error": None,
            }

            def _do_update():
                asset_url = _update_state["asset_url"]
                if not asset_url:
                    return
                from web.updater import download_update
                close_btn.disable()
                update_btn.disable()
                progress_container.style("display:block")
                _update_state["dl_progress"] = 0.0
                _dl_poll_timer.activate()

                is_mac = sys.platform == "darwin"

                def _download_and_apply():
                    try:
                        def _on_progress(downloaded, total):
                            if total > 0:
                                _update_state["dl_progress"] = downloaded / total

                        installer_path = download_update(asset_url, on_progress=_on_progress)
                        _update_state["dl_done_path"] = str(installer_path)
                    except Exception as exc:
                        _update_state["dl_error"] = str(exc)

                threading.Thread(target=_download_and_apply, daemon=True).start()

            def _dl_poll():
                """Poll download state from main thread and update UI."""
                pct = _update_state["dl_progress"]
                if pct >= 0:
                    progress_bar.value = pct
                    progress_label.text = f"Downloading\u2026 {int(pct * 100)}%"

                err = _update_state.get("dl_error")
                if err:
                    _dl_poll_timer.deactivate()
                    progress_label.text = f"Download failed: {err}"
                    progress_label.style("color:#dc2626")
                    close_btn.enable()
                    return

                done_path = _update_state.get("dl_done_path")
                if done_path:
                    _dl_poll_timer.deactivate()
                    _apply_update(Path(done_path))

            def _apply_update(installer_path: Path):
                is_mac = sys.platform == "darwin"
                if is_mac:
                    from web.updater import apply_macos_update
                    progress_label.text = "Installing update and restarting\u2026"
                    progress_bar.props("indeterminate")
                    try:
                        apply_macos_update(installer_path)
                        import time; time.sleep(0.5)
                        os._exit(0)
                    except Exception as exc:
                        progress_label.text = f"Update failed: {exc}"
                        progress_label.style("color:#dc2626")
                        close_btn.enable()
                else:
                    from web.updater import apply_windows_update
                    progress_label.text = "Launching installer and closing\u2026"
                    progress_bar.props("indeterminate")
                    try:
                        apply_windows_update(installer_path)
                        import time; time.sleep(0.5)
                        os._exit(0)
                    except Exception as exc:
                        progress_label.text = f"Update failed: {exc}"
                        progress_label.style("color:#dc2626")
                        close_btn.enable()

            _dl_poll_timer = ui.timer(0.3, _dl_poll, active=False)

            update_btn = ui.button(
                "Update & Restart", icon="system_update", on_click=_do_update
            ).props("no-caps unelevated color=primary")
            update_btn.visible = False

            def _open_releases():
                import webbrowser
                webbrowser.open(
                    "https://github.com/elijah286/expense-automation/releases"
                )
                dlg.close()

            releases_btn = ui.button(
                "View Releases", icon="open_in_new", on_click=_open_releases
            ).props("no-caps unelevated color=primary")
            releases_btn.visible = False

        def _show_result(info):
            spinner.visible = False
            check_again_btn.visible = True
            if not info:
                status_label.text = f"You're on the latest version (v{_VERSION})."
                status_label.style("color:#16a34a")
                return

            version = info["version"]
            is_mac = sys.platform == "darwin"
            is_frozen = getattr(sys, "frozen", False)
            asset_url = info.get("macos_url", "") if is_mac else info.get("windows_url", "")
            is_win = sys.platform == "win32"

            if is_frozen and asset_url and (is_mac or is_win):
                status_label.text = f"Version {version} is available!"
                status_label.style("color:#1e40af;font-weight:600")
                _update_state["asset_url"] = asset_url
                update_btn.visible = True
            elif asset_url:
                status_label.text = f"Version {version} is available!"
                status_label.style("color:#1e40af;font-weight:600")
                _update_state["asset_url"] = asset_url
                update_btn.visible = True
            else:
                status_label.text = (
                    f"Version {version} is available! Build is in progress\u2026"
                )
                status_label.style("color:#1e40af;font-weight:600")
                releases_btn.visible = True

            entries = []
            for entry in info.get("changelog", []):
                bullets = release_note_bullets(entry.get("description") or "")
                if bullets:
                    entries.append((entry.get("version", ""), bullets, entry.get("date", "")))
            if not entries:
                bullets = release_note_bullets(info.get("notes") or "")
                if bullets:
                    entries.append((version, bullets, ""))

            if entries:
                result_container.style("display:block")
                with result_container, ui.expansion("What's new").classes(
                    "w-full"
                ).props("dense header-class='text-sm text-slate-600 font-medium'").style(
                    "margin-top:8px;border:1px solid #e2e8f0;border-radius:8px;"
                    "background:#f8fafc;padding:0"
                ), ui.element("div").style("max-height:240px;overflow-y:auto"):
                    for ver, bullets, date in entries:
                        with ui.element("div").style(
                            "padding:6px 14px;border-bottom:1px solid #f1f5f9"
                        ):
                            with ui.row().classes("items-center gap-2"):
                                if ver:
                                    ui.label(ver).style(
                                        "background:#e0e7ff;color:#3730a3;padding:1px 8px;"
                                        "border-radius:999px;font-size:0.7rem;font-weight:600"
                                    )
                                if date:
                                    ui.label(date).style("font-size:0.7rem;color:#64748b")
                            with ui.element("ul").classes("pl-4 list-disc space-y-1 mt-1").style(
                                "font-size:0.82rem;color:#334155;line-height:1.4;overflow-wrap:anywhere"
                            ):
                                for bullet in bullets:
                                    with ui.element("li"):
                                        ui.label(bullet)

        _check_done = {"value": False, "info": None}

        def _check():
            # Always do a fresh check so we get the latest asset URLs
            result = check_for_update(_VERSION)
            with _update_lock:
                global _update_info, _update_checked
                _update_info = result
                _update_checked = True
            _check_done["info"] = result
            _check_done["value"] = True

        def _poll_check():
            if _check_done["value"]:
                poll_timer.deactivate()
                _show_result(_check_done["info"])

        poll_timer = ui.timer(0.3, _poll_check, active=False)

        def _start_check():
            status_label.text = "Checking for updates\u2026"
            status_label.style("font-size:0.9rem;color:#64748b")
            spinner.visible = True
            update_btn.visible = False
            releases_btn.visible = False
            progress_container.style("display:none")
            try:
                result_container.clear()
            except Exception:
                pass
            result_container.style("display:none")
            _update_state["asset_url"] = ""
            _update_state["dl_progress"] = -1.0
            _update_state["dl_done_path"] = None
            _update_state["dl_error"] = None
            _check_done["value"] = False
            _check_done["info"] = None
            threading.Thread(target=_check, daemon=True).start()
            poll_timer.activate()

        _start_check()

    dlg.open()


def _launch_splash() -> bool:
    """Show startup by itself so workspace actions and dialogs can't compete for focus."""
    progress = startup.get_progress()
    if progress is None and not _offer_launch_keychain():
        return False

    waiting_for_choice = startup.LaunchProgress(
        "Saved credentials are locked", "You can unlock them now or later in Settings.",
    )
    ui.add_head_html(BROWSER_STORAGE + LAUNCH_STYLE + KEYCHAIN_STYLE)
    ui.dark_mode(value=None)
    with ui.element("main").classes("ea-launch"), ui.element("section").classes("ea-launch-card"):
        ui.html(LAUNCH_BRAND)
        with ui.element("div").classes("ea-launch-flow"):
            with ui.element("div").classes("ea-launch-row"):
                status = ui.label().classes("ea-launch-status").props("role=status")
                percent_label = ui.label().classes("ea-launch-caption").props("aria-hidden=true")
            bar = ui.element("progress").classes("ea-launch-progress").props(
                'max=100 aria-label="Startup progress"'
            )
            detail = ui.label().classes("ea-launch-detail")

    def render(phase: startup.LaunchProgress, *, show_progress: bool = True) -> None:
        status.set_text(phase.message)
        detail.set_text(phase.detail)
        bar.set_visibility(show_progress)
        if phase.fraction is None:
            percent_label.set_text("")
            bar.props(remove="value")
        else:
            percent = int(phase.fraction * 100)
            percent_label.set_text(f"{percent}%")
            bar.props(f"value={percent}")

    def waiting_for_keychain() -> None:
        render(startup.LaunchProgress(
            "Waiting for macOS Keychain…", "Enter your password only if macOS asks in its own dialog.",
        ))

    async def poll() -> None:
        global _launch_keychain_offered
        phase = startup.get_progress()
        if phase is not None:
            render(phase)
            return
        timer.deactivate()
        if _offer_launch_keychain():
            _launch_keychain_offered = True
            render(waiting_for_choice, show_progress=False)
            await _show_keychain_secure_storage_dialog(on_continue=waiting_for_keychain)
        ui.navigate.reload()

    render(progress or waiting_for_choice, show_progress=progress is not None)
    timer = ui.timer(0.25, poll, immediate=False)
    return True


def _notify_launch_warnings() -> None:
    for message in startup.take_warnings():
        ui.notify(message, type="warning", timeout=10000)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

def _dashboard_next_step(
    stats: DashboardStats, matching: bool, start_matching: Callable[[ReceiptMode | None], Awaitable[None]],
    suggest_details: Callable[[ReceiptMode | None], Awaitable[None]],
) -> None:
    primary: tuple[str, str, str] | None = None
    ai_action: tuple[str, Callable[[ReceiptMode | None], Awaitable[None]]] | None = None
    matching_link = False
    if matching:
        title = "Suggesting expense details" if _is_task_running("Expense Details") else "Checking your receipts"
        detail = "Follow the progress in the activity bar below."
    elif not stats.total_transactions:
        title, detail = "Bring in your card transactions", "Open Transactions to import your card charges from Oracle."
        primary = ("Import from Oracle", "cloud_download", "/transactions")
    elif stats.needs_receipt:
        count = stats.needs_receipt
        title = "1 transaction needs a receipt" if count == 1 else f"{count:,} transactions need a receipt"
        detail = "Add the receipts you have, or review the remaining items in Matching."
        matching_link = True
    elif stats.not_assessed and not stats.total_receipts:
        title, detail = "Add your receipts", "Drop photos, PDFs, HTML or .eml files to pair them with your card charges."
    elif stats.not_assessed:
        title = "Find matches first"
        detail = "Run Auto-Match to check your receipts. Unmatched transactions are not necessarily missing a receipt."
        primary = (f"Run Auto-Match ({len(stats.auto_match_line_ids):,})", "auto_fix_high", "")
        ai_action = ("Auto-Match", start_matching)
    elif stats.needs_review:
        title, detail = "Review your receipt matches", "Confirm the receipts that go with each card charge."
        primary = ("Review matches", "fact_check", "/matching")
    elif stats.needs_expense_type:
        title, detail = "Finish expense details", "Suggest the remaining Oracle expense types without rematching receipts."
        primary = ("Suggest Expense Types", "auto_fix_high", "")
        ai_action = ("Suggest Expense Types", suggest_details)
    else:
        title, detail = "Ready for Oracle", "Open Submit to prepare your transactions in Oracle. Local reports are optional."
        primary = ("Open Submit", "send", "/submit")

    with ui.element("section").classes("dashboard-hero").props('aria-label="Next up"'):
        with ui.element("div").classes("dashboard-next"):
            ui.label("Next up").classes("dashboard-eyebrow")
            ui.html(title, tag="h2")
            ui.label(detail).classes("dashboard-muted").props("role=status")
            if primary:
                label, icon, destination = primary
                button = ui.button(
                    label, icon=icon, color=None,
                    on_click=(lambda: ui.navigate.to(destination)) if destination else None,
                ).props("no-caps unelevated").classes("dashboard-action dashboard-primary")
                if ai_action:
                    _bind_receipt_ai_action(button, *ai_action)
            elif matching_link:
                ui.link("Open Matching", "/matching").classes("dashboard-action dashboard-link")
        with ui.element("div").classes("dashboard-drop").props('role=group aria-label="Import receipts"'):
            ui.icon("file_upload", size="sm").props('aria-hidden="true"')
            with ui.column().classes("gap-0"):
                ui.label("Drop receipts here").classes("font-semibold")
                ui.label("Photos, PDFs, HTML or .eml files").classes("dashboard-muted text-xs")
            pick = ui.button("Choose files", color=None).props("no-caps").on(
                "click", js_handler="() => window.eaReceiptImport.pickFiles()",
            )
            if primary or matching:
                pick.props("outline").style("color:var(--dashboard-accent)")
            else:
                pick.props("unelevated").classes("dashboard-primary")


def _dashboard_progress(stats: DashboardStats) -> None:
    with ui.element("section").classes("dashboard-panel").props('aria-label="Report progress"'):
        with ui.element("div").classes("dashboard-panel-header"):
            ui.html("Report progress", tag="h2")
            if stats.total_transactions:
                ui.label(f"{stats.ready:,} of {stats.total_transactions:,} ready").classes("dashboard-muted text-sm")
        if not stats.total_transactions:
            ui.label("No open card transactions.").classes("dashboard-muted text-sm")
            return
        ui.linear_progress(stats.ready / stats.total_transactions, size="6px", show_value=False, color="positive").props(
            'rounded aria-label="Card transactions ready"',
        ).classes("dashboard-progress")
        progress = " · ".join(
            f"{count:,} {label}" for count, label in (
                (stats.needs_receipt, "without a receipt"),
                (stats.needs_review, "to review"),
                (stats.not_assessed, "not yet assessed"),
                (stats.needs_expense_type, "without an expense type"),
            ) if count
        )
        ui.label(progress or "All card transactions are ready.").classes("dashboard-muted text-sm")


def _dashboard_duration(minutes: int) -> str:
    hours, remainder = divmod(minutes, 60)
    if not hours:
        return f"{remainder} min"
    return f"{hours:,} h {remainder} min" if remainder else f"{hours:,} h"


def _dashboard_impact(impact: DashboardImpact | None) -> None:
    with ui.element("section").classes("dashboard-panel").props('aria-label="Personal impact"'):
        with ui.element("div").classes("dashboard-panel-header"):
            ui.html("Personal impact", tag="h2")
            ui.label("On this device").classes("dashboard-pill dashboard-muted text-xs")
        if impact is None:
            ui.label("Time estimate unavailable. Check History or the activity log.").classes("dashboard-muted text-sm")
            return
        with ui.row().classes("items-baseline gap-x-2 gap-y-0"):
            ui.label(_dashboard_duration(impact.minutes_this_month)).classes("dashboard-number")
            ui.label("estimated saved this month").classes("dashboard-muted text-sm")
        ui.label(f"{_dashboard_duration(impact.minutes_all_time)} all time").classes("dashboard-muted text-sm")
        lines = impact.lines_this_month
        reports = impact.reports_this_month
        with ui.element("details").classes("text-sm"):
            ui.html("How this is estimated", tag="summary").classes("dashboard-link")
            ui.label(
                f"{lines:,} assisted card transaction{'s' if lines != 1 else ''} this month "
                f"at {ESTIMATED_MINUTES_PER_ASSISTED_LINE} minutes each, plus "
                f"{reports:,} submitted report{'s' if reports != 1 else ''} "
                f"at {ESTIMATED_MINUTES_PER_ASSISTED_REPORT} minutes of overhead each. "
                "A transaction counts once after you mark its report as submitted, if the app matched its receipt "
                "and filled its expense details in Oracle. Each report with an assisted transaction counts once. "
                "This is a pilot estimate, not measured time."
            ).classes("dashboard-muted mt-1")


@ui.page("/")
async def page_dashboard():
    if _launch_splash():
        return
    page_frame("Dashboard")
    if not svc.credentials_ready():
        ui.navigate.to("/settings")
        return
    _notify_launch_warnings()

    def _matching_active() -> bool:
        return any(_is_task_running(task) for task in ("Matching", "Scan & Match", "Expense Details"))

    matching = _matching_active()
    stats = await run.io_bound(svc.get_dashboard_stats)
    if stats is None:
        return
    try:
        impact = await run.io_bound(svc.get_dashboard_impact)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        activity_log.emit("warning", f"Could not calculate the local time estimate: {exc}")
        impact = None

    def _match_started() -> None:
        nonlocal matching
        if not matching:
            matching = True
            _render_workspace.refresh()

    async def _match(displayed_default: ReceiptMode | None) -> None:
        await _start_auto_match(
            visible_ids=stats.auto_match_line_ids, on_started=_match_started, displayed_default=displayed_default,
        )

    async def _suggest_details(displayed_default: ReceiptMode | None) -> None:
        line_ids = stats.expense_details_line_ids
        count = len(line_ids)
        await _run_receipt_ai_job(
            "Expense Details", "suggest missing Oracle expense types",
            lambda ai, _: svc.suggest_expense_details_for_lines(line_ids, ai=ai),
            use="description", target="/matching", on_started=_match_started, displayed_default=displayed_default,
            details=f"Expense types will be suggested for {count:,} transaction{'s' if count != 1 else ''}.",
        )

    @ui.refreshable
    def _render_workspace():
        _dashboard_next_step(stats, matching, _match, _suggest_details)
        with ui.element("section").classes("dashboard-snapshot").props('aria-label="Workspace snapshot"'):
            for value, label, href in (
                (stats.total_transactions, "Open card transactions", "/transactions"),
                (stats.total_receipts, "Receipt files", "/documents"),
                (stats.needs_review, "Matches to review", "/matching"),
            ):
                with ui.link(target=href).classes("dashboard-stat"):
                    ui.label(f"{value:,}").classes("dashboard-number")
                    ui.label(label).classes("dashboard-muted text-sm")
        with ui.element("div").classes("dashboard-details"):
            _dashboard_progress(stats)
            _dashboard_impact(impact)

    async def _poll_matching() -> None:
        nonlocal matching, stats
        active = _matching_active()
        if active == matching:
            return
        if not active:
            current = await run.io_bound(svc.get_dashboard_stats)
            if current is None or _matching_active():
                return
            stats = current
        matching = active
        _render_workspace.refresh()

    with ui.element("main").classes("page-container dashboard"):
        with ui.element("header").classes("dashboard-heading"):
            ui.html("Your expenses", tag="h1")
            ui.label("See what's open and what to do next.").classes("dashboard-muted")
        _render_workspace()
    ui.timer(0.5, _poll_matching)


# ---------------------------------------------------------------------------
# Documents (receipts)
# ---------------------------------------------------------------------------

def _receipt_import_html(report_id: str) -> str:
    """Share the receipt upload flow between file drops and the picker."""
    documents_url = _activity_target("/documents", report_id)
    return (
        """
<script>
(function () {
    if (window.eaReceiptImport) return;
    const documentsUrl = __DOCUMENTS_URL__;
    const extensions = __ALLOWED_EXTENSIONS__;
    const storageKey = "ea-receipt-import";
    const overlayId = "ea-doc-drop-overlay";
    // Take the handoff from this navigation, not a later drop on this page.
    let pending = location.pathname === "/documents" ? sessionStorage.getItem(storageKey) : null;
    let dragDepth = 0;
    let uploading = false;

    function ensureOverlay() {
        let el = document.getElementById(overlayId);
        if (el) return el;
        el = document.createElement("div");
        el.id = overlayId;
        el.style.cssText = "position:fixed;inset:0;z-index:100000;display:none;"
            + "align-items:center;justify-content:center;pointer-events:none;"
            + "background:rgba(37,99,235,0.10);backdrop-filter:blur(2px);"
            + "-webkit-backdrop-filter:blur(2px);";
        const card = document.createElement("div");
        card.style.cssText = "display:flex;flex-direction:column;align-items:center;"
            + "gap:10px;border:3px dashed #3b82f6;border-radius:20px;padding:44px 60px;"
            + "background:rgba(255,255,255,0.97);box-shadow:0 24px 60px rgba(0,0,0,0.18);"
            + "font-family:Inter,system-ui,sans-serif;text-align:center;";
        card.innerHTML =
            '<span class="material-icons" style="font-size:46px;color:#3b82f6">cloud_upload</span>'
            + '<div style="font-size:1.2rem;font-weight:700;color:#1e293b">Drop to add files</div>'
            + '<div style="font-size:0.85rem;color:#64748b">Photos, PDFs, HTML receipts or exported email</div>';
        el.appendChild(card);
        document.body.appendChild(el);
        return el;
    }

    function dragHasFiles(e) {
        return Array.from(e.dataTransfer?.types ?? []).includes("Files");
    }

    function hide() {
        dragDepth = 0;
        const el = document.getElementById(overlayId);
        if (el) el.style.display = "none";
    }

    function notify(message, type, options = {}) {
        return Quasar.Notify.create({message, type, position: "top", ...options});
    }

    async function upload(batch) {
        if (uploading) {
            notify("Wait for the current import to finish.", "warning");
            return;
        }
        const dropped = Array.from(batch);
        const files = dropped.filter(file => {
            const dot = file.name.lastIndexOf(".");
            return dot > 0 && extensions.includes(file.name.slice(dot).toLowerCase());
        });
        if (!files.length) {
            notify("Choose images, PDFs, HTML receipts or exported email (.eml).", "warning");
            return;
        }
        const form = new FormData();
        for (const file of files) form.append("files", file);
        uploading = true;
        const dismiss = notify(
            `Adding ${files.length} file${files.length === 1 ? "" : "s"}...`,
            "ongoing", {timeout: 0, group: false},
        );
        try {
            const response = await fetch("/api/upload", {method: "POST", body: form});
            if (!response.ok) throw new Error(`Upload returned HTTP ${response.status}`);
            const {imported, accepted} = await response.json();
            if (!Array.isArray(imported) || !imported.every(path => typeof path === "string")) {
                throw new Error("Missing imported receipt paths");
            }
            if (!imported.length) {
                notify("No files were added.", "warning");
                return;
            }
            sessionStorage.setItem(storageKey, JSON.stringify({
                imported, skipped: dropped.length - (accepted ?? imported.length),
            }));
            location.assign(documentsUrl);
        } catch (error) {
            console.error("Receipt import failed:", error);
            notify("Could not finish importing. Check Documents before trying again.", "negative");
        } finally {
            dismiss();
            uploading = false;
        }
    }

    function pickFiles() {
        const input = document.createElement("input");
        input.type = "file";
        input.multiple = true;
        input.accept = extensions.join(",");
        input.hidden = true;
        input.onchange = () => {
            if (input.files.length) upload(input.files);
            input.remove();
        };
        input.oncancel = () => input.remove();
        document.body.appendChild(input);
        input.click();
    }

    function reveal() {
        if (pending === null) return;
        const {imported, skipped} = JSON.parse(pending);
        if (sessionStorage.getItem(storageKey) === pending) sessionStorage.removeItem(storageKey);
        pending = null;
        emitEvent("receipt_imported", imported);
        if (skipped > 0) {
            notify(`${skipped} file${skipped === 1 ? " was" : "s were"} not added.`, "warning");
        }
    }

    function onDragEnter(e) {
        if (!dragHasFiles(e)) return;
        e.preventDefault();
        dragDepth++;
        ensureOverlay().style.display = "flex";
    }
    function onDragOver(e) {
        if (!dragHasFiles(e)) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = "copy";
    }
    function onDragLeave(e) {
        if (!dragHasFiles(e)) return;
        dragDepth--;
        if (dragDepth <= 0) hide();
    }
    function onDrop(e) {
        if (!dragHasFiles(e)) return;
        e.preventDefault();
        hide();
        upload(e.dataTransfer.files);
    }

    function bind() {
        window.addEventListener("dragenter", onDragEnter, true);
        window.addEventListener("dragover", onDragOver, true);
        window.addEventListener("dragleave", onDragLeave, true);
        window.addEventListener("drop", onDrop, true);
    }

    window.eaReceiptImport = {pickFiles, reveal};
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", bind, {once: true});
    } else {
        bind();
    }
})();
</script>
"""
    ).replace("__DOCUMENTS_URL__", json.dumps(documents_url)).replace(
        "__ALLOWED_EXTENSIONS__", json.dumps(sorted(ALLOWED_EXTENSIONS)),
    )


def _receipt_activity_key(path: str) -> str:
    return sha256(os.fsencode(path)).hexdigest()


# Set src near the viewport rather than relying on WebKit's native lazy loading.
_RECEIPT_LIST_PREVIEWS_JS = """
(() => {
    const list = getHtmlElement(__LIST_ID__);
    const selector = "img[data-receipt-preview]";
    const previews = new IntersectionObserver(entries => {
        for (const {target, isIntersecting} of entries) {
            if (!isIntersecting || !list.contains(target)) continue;
            previews.unobserve(target);
            target.src = target.dataset.receiptPreview;
        }
    }, {rootMargin: "480px 0px"});

    function watch(image) {
        if (!image.hasAttribute("src")) previews.observe(image);
    }
    function eachImage(node, callback) {
        if (node.nodeType !== Node.ELEMENT_NODE) return;
        if (node.matches(selector)) callback(node);
        node.querySelectorAll(selector).forEach(callback);
    }

    list.addEventListener("load", ({target}) => {
        if (target.matches(selector)) target.parentElement.classList.add("preview-ready");
    }, true);
    eachImage(list, watch);
    const mutations = new MutationObserver(changes => {
        for (const {addedNodes, removedNodes} of changes) {
            for (const node of removedNodes) eachImage(node, image => {
                if (!list.contains(image)) previews.unobserve(image);
            });
            for (const node of addedNodes) eachImage(node, watch);
        }
    });
    mutations.observe(list, {childList: true, subtree: true});
    list.stopReceiptPreviews = () => {
        mutations.disconnect();
        previews.disconnect();
    };
})();
"""


_RECEIPT_COLUMNS = (
    Column("preview", "Preview", 64), Column("scanned", "Scanned", 70),
    Column("vendor", "Vendor / File", 128, 4), Column("amount", "Amount", 96, 1),
    Column("date", "Date", 100, 1), Column("added", "Added", 100, 1), Column("taken", "Taken", 100, 1),
    Column("parse", "Parse", 66, .65), Column("status", "Status", 110, 1),
)
_DOCUMENT_COLUMNS = (Column("select", width=28), *_RECEIPT_COLUMNS, Column("remove", width=36))
_RECEIPT_PICKER_COLUMNS = (*_RECEIPT_COLUMNS, Column("assign", "Assign", 128))


def _receipt_matches_search(r: ReceiptDoc, query: str, scan_state: ReceiptScanState | None) -> bool:
    haystack = " ".join([
        r.vendor, r.vendor_english, r.filename, r.display_total,
        r.display_date, r.date_added, r.photo_taken_date, "not reviewed" if r.scannable and not r.analyzed else "",
        "unavailable" if not r.available else "used" if r.used else "",
        scan_state or "",
        *merchant_place(r.raw_analysis.get("merchant_location")).values(),
    ]).lower()
    return query in haystack


@ui.page("/documents")
async def page_documents(request: Request):
    report_id = (request.query_params.get("report") or "").strip()
    initial_receipt = request.query_params.get("receipt", "")
    unavailable_only = request.query_params.get("filter") == "unavailable"
    page_frame("Documents", report_id)
    ui.add_head_html(_CARD_ZOOM_JS)

    page, doc_detail_rail, doc_detail_slot = _detail_rail(
        "Receipt preview", on_close=lambda: _clear_selection(),
    )

    with page:

        state: dict[str, Any] = {
            "selected": set(), "sort_col": None, "sort_asc": True, "search": "",
            "selected_doc": None, "selection_anchor": None,
        }
        imported_paths: set[str] = set()

        header_container = ui.element("div")
        search_container = ui.element("div")
        results_container = ui.element("div")
        row_slots: dict[str, ui.element] = {}
        row_signatures: dict[str, tuple] = {}
        row_selection_controls: dict[str, tuple[ui.element, ui.checkbox]] = {}
        displayed_paths: list[str] = []
        shown_detail: ReceiptDoc | None = None
        summary_state = None

        def _read_document_snapshot() -> tuple[
            dict[str, ReceiptDoc], dict[str, Decimal | None], bool, int, dict[str, ReceiptScanState],
        ]:
            scans = activity_log.get_receipt_scans()
            receipts = svc.get_receipts()
            has_scans = any(r.analyzed for r in receipts)
            unavailable_count = sum(not r.available for r in receipts)
            line_ids = {
                lid for r in receipts if r.available for lid in (*r.matched_line_ids, *r.used_by_line_ids)
            }
            return (
                {r.source_file: r for r in receipts},
                svc.get_usd_transaction_amounts(line_ids),
                has_scans,
                unavailable_count,
                scans,
            )

        initial_snapshot = await run.io_bound(_read_document_snapshot)
        if initial_snapshot is None:
            return
        receipt_snapshot, usd_amounts, has_scans, unavailable_count, receipt_scans = initial_snapshot
        refresh_lock = asyncio.Lock()

        @ui.refreshable
        def _render_unavailable_receipts():
            if not unavailable_count and not unavailable_only:
                return
            with ui.row().classes("w-full items-center gap-x-3 gap-y-1 mb-4 px-4 py-3 rounded-lg").style(
                "background:var(--bg-surface);border:1px solid var(--border-default)"
            ):
                if unavailable_count:
                    ui.icon("error", color="negative").props("aria-hidden=true")
                    ui.label(
                        f"{unavailable_count} receipt original{'s' if unavailable_count != 1 else ''} unavailable"
                    ).classes("font-semibold")
                if unavailable_only:
                    if unavailable_count:
                        ui.label("Select unavailable entries and choose Remove above the list.").classes("text-sm")
                    ui.link("Show all receipts", _activity_target("/documents", report_id))
                else:
                    ui.link("Show unavailable receipts", _UNAVAILABLE_RECEIPTS_URL)

        async def _refresh_documents():
            nonlocal receipt_snapshot, usd_amounts, has_scans, unavailable_count, receipt_scans
            async with refresh_lock:
                snapshot = await run.io_bound(_read_document_snapshot)
                if snapshot is None or results_container.is_deleted:
                    return
                receipts, amounts, any_scans, unavailable, scans = snapshot
                if unavailable != unavailable_count:
                    unavailable_count = unavailable
                    _render_unavailable_receipts.refresh()
                if (receipts == receipt_snapshot and amounts == usd_amounts
                        and any_scans == has_scans and scans == receipt_scans):
                    return
                usd_amounts = amounts
                has_scans = any_scans
                receipt_scans = scans
                # Rescans can reorder the persisted records. Keep the user's unsorted list in place.
                receipt_snapshot = {
                    path: receipts[path] for path in receipt_snapshot if path in receipts
                }
                receipt_snapshot.update(receipts)
                _render_documents()

        def _receipt_work_running() -> bool:
            return any(_is_task_running(name) for name in _RECEIPT_SCAN_TASKS)

        was_scanning = _receipt_work_running()

        async def _analysis_poll():
            nonlocal was_scanning
            scanning = _receipt_work_running()
            if scanning or was_scanning:
                await _refresh_documents()
                was_scanning = scanning or _receipt_work_running()

        ui.timer(1.0, _analysis_poll)

        def _doc_toggle_sort(col: str):
            if state["sort_col"] == col:
                state["sort_asc"] = not state["sort_asc"]
            else:
                state["sort_col"] = col
                state["sort_asc"] = True
            _render_documents()

        def _select_doc(source_file: str, *, shift: bool = False):
            if shift:
                state["selected_doc"] = None
                paths = displayed_paths
                anchor = state["selection_anchor"]
                if anchor in paths and source_file in paths:
                    lo, hi = sorted((paths.index(anchor), paths.index(source_file)))
                    state["selected"].update(paths[lo : hi + 1])
                else:
                    state["selected"].add(source_file)
                    state["selection_anchor"] = source_file
            else:
                state["selected_doc"] = source_file
                state["selection_anchor"] = source_file
                state["selected"] = {source_file}
            _sync_doc_selection()

        def _select_all_value() -> bool | None:
            if not state["selected"]:
                return False
            return True if len(state["selected"]) == len(row_selection_controls) else None

        def _sync_doc_selection():
            selected = state["selected"]
            if state["selection_anchor"] not in selected:
                state["selection_anchor"] = None
            if state["selected_doc"] not in selected:
                state["selected_doc"] = None
            focused_path = state["selected_doc"]
            for path, (row, checkbox) in row_selection_controls.items():
                checked = path in selected
                if checked != ("receipt-checked" in row.classes):
                    row.classes(toggle="receipt-checked")
                if (path == focused_path) != ("receipt-selected" in row.classes):
                    row.classes(toggle="receipt-selected")
                checkbox.set_value(checked)

            _set_table_selection(selection_toolbar, selection_count, len(selected))
            clear_selected_scans.set_enabled(any(receipt_snapshot[path].analyzed for path in selected))
            rescan_selection_button.set_enabled(any(receipt_snapshot[path].scannable for path in selected))
            table_header.style("border-radius:0" if selected else "border-radius:8px 8px 0 0")
            select_all.set_value(_select_all_value())
            _sync_doc_detail_rail()

        def _toggle_select_all_docs(e):
            if e.value == _select_all_value():
                return
            if e.value:
                state["selected"] = set(displayed_paths)
                state["selected_doc"] = None
                state["selection_anchor"] = None
                _sync_doc_selection()
            else:
                _clear_selection()

        def _clear_selection():
            state["selected"] = set()
            _sync_doc_selection()

        async def _confirm_remove_documents(paths: list[str]) -> None:
            n = len(paths)
            if not n:
                return
            has_files = any(path in receipt_snapshot and receipt_snapshot[path].available for path in paths)
            with ui.dialog().props('aria-label="Remove Documents"') as dlg, ui.card().classes(
                "w-full max-w-lg gap-4 rounded-xl p-6"
            ):
                ui.label("Remove Documents").classes("text-lg font-bold")
                ui.label(f"Remove {n} receipt{'s' if n != 1 else ''} from the documents list?").classes("text-sm")
                if has_files:
                    ui.label("Choose whether to keep the files on disk or permanently delete them.").classes("text-sm")
                with ui.row().classes("w-full items-center justify-end gap-2"):
                    ui.button("Cancel", on_click=dlg.close).props("flat no-caps autofocus")
                    ui.button(
                        "Remove and keep files" if has_files else f"Remove {n}",
                        on_click=lambda: dlg.submit(False),
                    ).props("outline no-caps")
                    if has_files:
                        ui.button("Remove and delete files", on_click=lambda: dlg.submit(True)).props(
                            "color=negative no-caps unelevated"
                        )
            try:
                delete_files = await dlg
            finally:
                dlg.delete()
            if delete_files is None:
                return
            try:
                async with _documents_mutation_lock:
                    removed = await run.io_bound(svc.remove_receipts, paths, delete_files=delete_files)
            except (OSError, ValueError) as exc:
                ui.notify(f"Could not remove all selected receipts. {exc}", type="negative")
            else:
                state["selected"].difference_update(paths)
                ui.notify(
                    f"Removed {removed} receipt{'s' if removed != 1 else ''}" if removed else
                    "The selected receipts were already removed.",
                    type="positive" if removed else "info",
                )
            await _refresh_documents()

        async def _confirm_remove_selected():
            await _confirm_remove_documents(list(state["selected"]))

        async def _start_rescan(
            paths: list[str], action: str, *, details: str = "", clear_selection: bool = False,
            displayed_default: ReceiptMode | None,
        ) -> None:
            receipt = _receipt_activity_key(paths[0]) if len(paths) == 1 else ""

            def on_started():
                nonlocal was_scanning
                was_scanning = True
                if clear_selection:
                    state["selected"].difference_update(paths)
                    _sync_doc_selection()

            await _run_receipt_ai_job(
                "Receipt Rescan",
                action,
                lambda ai, on_status: svc.rescan_receipts(
                    paths, on_status=on_status, ai=ai, on_receipt_status=on_status,
                ),
                use="scan",
                details=details,
                target=_activity_target("/documents", report_id, receipt=receipt),
                on_started=on_started,
                displayed_default=displayed_default,
            )

        async def _offer_rescan_reviewed(displayed_default: ReceiptMode | None):
            paths = [path for path in displayed_paths if receipt_snapshot[path].analyzed and receipt_snapshot[path].scannable]
            if not paths:
                message = (
                    "No receipt originals are available to scan in this view. "
                    "Clear your filters or use Add Files to import receipts."
                )
                if unavailable_count:
                    _notify_receipt_notice({"notice": message, "unavailable_receipt_count": unavailable_count})
                else:
                    ui.notify(message, type="info")
                return

            count = len(paths)
            noun = "receipt" if count == 1 else "receipts"
            title = "No unreviewed receipts"
            with ui.dialog().props(f'aria-label="{title}"') as dialog, ui.card().classes(
                "w-full max-w-lg gap-4 rounded-xl p-6"
            ):
                ui.label(title).classes("text-lg font-bold")
                ui.label(
                    "Changing receipt processing modes keeps existing scans. "
                    f"You can rescan {count} available reviewed {noun} "
                    "in this view with your chosen provider."
                ).classes("text-sm")
                ui.label("To rescan a smaller batch, select those receipts and choose Rescan.").classes("text-sm")
                with ui.row().classes("w-full justify-end gap-2"):
                    ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("flat no-caps autofocus")
                    ui.button("Rescan Available Receipts", on_click=lambda: dialog.submit(True)).props(
                        "no-caps unelevated color=primary"
                    ).classes("action-btn")
            try:
                confirmed = (await dialog) is True
            finally:
                dialog.delete()
            if confirmed:
                await _start_rescan(
                    paths, f"rescan {count} reviewed {noun}",
                    details="Rescanning replaces existing analysis for these files, including edited scan fields.",
                    displayed_default=displayed_default,
                )

        def _pending_rescan_paths() -> list[str]:
            return [path for path in displayed_paths
                    if receipt_snapshot[path].rescan_pending and path not in receipt_scans]

        async def _resume_rescan(displayed_default: ReceiptMode | None):
            if _receipt_work_running():
                ui.notify("Finish or stop the current receipt scan before resuming.", type="warning")
                return
            await _refresh_documents()
            paths = _pending_rescan_paths()
            if not paths:
                ui.notify("No unfinished receipt rescans in this view.", type="info")
                return
            count = len(paths)
            await _start_rescan(
                paths, f"rescan {count} unfinished receipt{'s' if count != 1 else ''}",
                details="Only the unfinished receipts in this view will be rescanned. Existing analysis is replaced after a successful scan.",
                displayed_default=displayed_default,
            )

        async def _start_review(displayed_default: ReceiptMode | None):
            receipts = await run.io_bound(svc.get_receipts)
            if receipts is None:
                return
            if all(r.analyzed or not r.scannable for r in receipts):
                await _refresh_documents()
                if _pending_rescan_paths():
                    ui.notify("An interrupted rescan has unfinished receipts. Choose Resume Rescan to continue.", type="info")
                else:
                    await _offer_rescan_reviewed(displayed_default)
                return

            def on_started():
                nonlocal was_scanning
                was_scanning = True

            await _run_receipt_ai_job(
                "Receipt Analysis",
                "scan unreviewed receipts",
                lambda ai, on_status: svc.analyze_receipts(on_status=on_status, ai=ai, on_receipt_status=on_status),
                use="scan",
                target=_activity_target("/documents", report_id),
                on_started=on_started,
                displayed_default=displayed_default,
            )

        async def _confirm_rescan_selected(displayed_default: ReceiptMode | None):
            paths = [
                path for path in displayed_paths if path in state["selected"] and receipt_snapshot[path].scannable
            ]
            n = len(paths)
            if not n:
                return
            details = "Rescanning replaces any existing analysis for the selected files."
            if n < len(state["selected"]):
                details += " Submitted and unavailable receipts will be skipped."
            await _start_rescan(
                paths,
                f"rescan {n} receipt{'s' if n != 1 else ''}",
                details=details,
                clear_selection=True,
                displayed_default=displayed_default,
            )

        def _on_search(e):
            state["search"] = e.args or ""
            _render_documents()

        def _make_remove_single(path):
            async def _do():
                await _confirm_remove_documents([path])
            return _do

        def _make_rescan_single(path):
            async def _do(displayed_default: ReceiptMode | None):
                await _start_rescan([path], "rescan this receipt", displayed_default=displayed_default)
            return _do

        def _toggle_doc_checkbox(e: events.GenericEventArguments, path: str) -> None:
            checked, shift = e.args
            if shift:
                _select_doc(path, shift=True)
                return
            state["selected_doc"] = None
            if checked:
                state["selected"].add(path)
                state["selection_anchor"] = path
            else:
                state["selected"].discard(path)
            _sync_doc_selection()

        def _render_one_row(r: ReceiptDoc):
            path = r.source_file
            row_selection_controls[path] = _receipt_row(
                r,
                scan_state=receipt_scans.get(path),
                selected=path in state["selected"],
                focused=state["selected_doc"] == path,
                on_row_click=lambda e: _select_doc(path, shift=e.args["shiftKey"]),
                on_remove=_make_remove_single(path),
                on_rescan=_make_rescan_single(path),
                on_checkbox=lambda e: _toggle_doc_checkbox(e, path),
            )

        def _update_summary(receipts: list[ReceiptDoc], total_count: int, searching: bool) -> None:
            nonlocal summary_state
            filtered_count = len(receipts)
            available = [r for r in receipts if r.available]
            line_ids = {
                lid for r in available for lid in (*r.matched_line_ids, *r.used_by_line_ids)
            }
            amounts = [usd_amounts[lid] for lid in line_ids if lid in usd_amounts]
            total_amt = sum((amount for amount in amounts if amount is not None), Decimal(0))
            missing_usd = amounts.count(None)
            filtered_used = sum(1 for r in available if r.used)
            filtered_matched = sum(1 for r in available if r.matched and not r.used)
            filtered_unmatched = sum(1 for r in available if r.analyzed and not r.matched and not r.used)
            filtered_unreviewed = sum(1 for r in available if r.scannable and not r.analyzed)
            summary = (
                total_count, filtered_count, searching, total_amt, missing_usd,
                filtered_used, filtered_matched, filtered_unmatched, filtered_unreviewed,
            )
            if summary == summary_state:
                return
            summary_state = summary
            summary_slot.clear()
            with summary_slot, ui.row().classes("items-center gap-4 mb-5"):
                count_text = (
                    f"{filtered_count} of {total_count} receipt{'s' if total_count != 1 else ''}"
                    if searching else
                    f"{total_count} receipt{'s' if total_count != 1 else ''}"
                )
                ui.label(count_text).classes(
                    "text-sm font-semibold text-slate-600"
                )
                sign = "-" if total_amt < 0 else ""
                total_text = f"· USD transaction total: {sign}${abs(total_amt):,.2f}"
                if missing_usd:
                    total_text += f" ({missing_usd} without USD amounts)"
                ui.label(total_text).classes("text-sm text-slate-500")
                if filtered_used:
                    ui.html(
                        f'<span class="confidence-badge badge-high">'
                        f'{filtered_used} used</span>'
                    )
                if filtered_matched:
                    ui.html(
                        f'<span style="display:inline-flex;align-items:center;gap:4px;'
                        f'padding:2px 8px;border-radius:12px;background:#dbeafe;'
                        f'color:#1d4ed8;font-size:0.7rem;font-weight:600">'
                        f'{filtered_matched} matched</span>'
                    )
                if filtered_unmatched:
                    ui.html(
                        f'<span class="confidence-badge badge-unmatched">'
                        f'{filtered_unmatched} unmatched</span>'
                    )
                if filtered_unreviewed:
                    ui.html(
                        f'<span class="confidence-badge badge-medium">'
                        f'{filtered_unreviewed} not reviewed</span>'
                    )

        def _render_documents():
            nonlocal displayed_paths
            receipts = [r for r in receipt_snapshot.values() if not unavailable_only or not r.available]
            total_count = len(receipts)
            used_count = sum(1 for r in receipt_snapshot.values() if r.used)
            unreviewed_count = sum(1 for r in receipt_snapshot.values() if r.scannable and not r.analyzed)
            remove_used_button.set_text(f"Remove Used ({used_count})")
            remove_used_button.set_visibility(bool(used_count) and not unavailable_only)
            clear_scans_button.set_visibility(has_scans and not unavailable_only)
            review_button.set_visibility(not unavailable_only)
            review_button.set_text(
                f"Scan Unreviewed ({unreviewed_count})" if unreviewed_count else "Scan Unreviewed"
            )
            search_container.set_visibility(bool(total_count))
            empty_receipts.set_visibility(not total_count)
            summary_slot.set_visibility(bool(total_count))
            column_layout.set_visibility(bool(total_count))

            query = state["search"].strip().lower()
            if query:
                receipts = [r for r in receipts if _receipt_matches_search(r, query, receipt_scans.get(r.source_file))]
            pending_rescan_count = sum(r.rescan_pending and r.source_file not in receipt_scans for r in receipts)
            resume_rescan_button.set_text(f"Resume Rescan ({pending_rescan_count})")
            resume_rescan_button.set_visibility(bool(pending_rescan_count))
            if total_count:
                _update_summary(receipts, total_count, bool(query))

            sc, sa = state["sort_col"], state["sort_asc"]
            key_funcs = {
                "vendor": lambda r: (r.display_vendor or r.filename).lower(),
                "amount": lambda r: _safe_amount_float(r.total),
                "date": lambda r: _parse_date_sort_key(r.date),
                "added": lambda r: r.date_added,
                "taken": lambda r: r.photo_taken_date,
                "scanned": lambda r: r.analyzed,
                "parse": lambda r: r.confidence,
                "status": lambda r: (r.available, r.used),
            }
            sort_key = key_funcs.get(sc)
            if sort_key:
                receipts.sort(key=sort_key, reverse=not sa)
            for col, (label, element) in sort_labels.items():
                element.set_text(f"{label}{_sort_arrow(sc, sa, col)}")
                element.classes(add="receipt-sort-active" if sc == col else None,
                                remove="receipt-sort-active" if sc != col else None)

            order = [r.source_file for r in receipts]
            visible_paths = set(order)
            state["selected"].intersection_update(visible_paths)

            for path in row_slots.keys() - visible_paths:
                row_slots.pop(path).delete()
                row_signatures.pop(path)
                row_selection_controls.pop(path)
            for r in receipts:
                path = r.source_file
                signature = (
                    r.filename, r.vendor, r.vendor_english, r.display_total, r.display_date, r.photo_taken_date, r.date_added,
                    r.raw_analysis.get("date_basis"), r.raw_analysis.get("transaction_canceled"),
                    r.confidence, r.available, r.analyzed, r.used, r.matched, r.is_image, r.rotation,
                    len(r.used_by_line_ids), len(r.matched_line_ids),
                    r.rescan_pending, receipt_scans.get(path),
                )
                if row_signatures.get(path) == signature:
                    continue
                if path not in row_slots:
                    with rows_container:
                        row_slots[path] = ui.element("div")
                    if path in imported_paths:
                        row_slots[path].classes("receipt-import-highlight")
                else:
                    row_slots[path].clear()
                with row_slots[path]:
                    _render_one_row(r)
                row_signatures[path] = signature
            if order != displayed_paths:
                for index, path in enumerate(order):
                    slot = row_slots[path]
                    if rows_container.default_slot.children[index] is not slot:
                        slot.move(target_index=index)
                displayed_paths = order

            select_all.set_enabled(bool(receipts))
            no_matches.set_visibility(not receipts and bool(total_count))
            _sync_doc_selection()

        def _render_doc_detail_content(doc: ReceiptDoc):
            if not doc.available:
                with ui.element("div").classes("detail-panel-header"):
                    ui.label(doc.filename).classes("text-lg font-bold break-all")
                    with ui.row().classes("gap-2 items-center text-sm font-semibold"):
                        ui.icon("error", color="negative").props("aria-hidden=true")
                        ui.label("Original receipt unavailable")
                with ui.element("div").classes("detail-panel-body"):
                    ui.label(doc.source_file).classes("text-sm text-slate-500 break-all")
                    ui.label("Use Remove above the list to remove this entry.").classes("text-sm mt-2")
                return
            raw = doc.raw_analysis or {}

            async def _save_field(field: str, value: str, current: str, label: str, *, confirm=False):
                if value == current and not confirm:
                    return
                async with _documents_mutation_lock:
                    updated = await run.io_bound(svc.update_receipt_fields, doc.source_file, {field: value})
                if not updated:
                    if field == "receipt_date" and value:
                        ui.notify("Could not save the date. Use a valid YYYY-MM-DD date.", type="warning")
                        return
                    ui.notify(f"Could not update {label.lower()} for this receipt.", type="warning")
                    return
                ui.notify(f"{label} updated", type="positive")
                await _refresh_documents()

            with ui.element("div").classes("detail-panel"):
                # Color bar
                conf_color = (
                    "#16a34a" if doc.confidence >= 0.85
                    else ("#d97706" if doc.confidence >= 0.6 else "#6b7280")
                )
                ui.element("div").style(f"height:4px;background:{conf_color};width:100%")

                # Header with editable vendor and date
                with ui.element("div").classes("detail-panel-header"):
                    displayed_vendor = doc.display_vendor
                    vendor_input = ui.input(
                        label="Vendor",
                        value=displayed_vendor,
                        placeholder=doc.filename,
                    ).props("dense outlined").classes("w-full").style(
                        "font-size:0.95rem;"
                    )

                    def _save_vendor():
                        return _save_field("vendor", (vendor_input.value or "").strip(), displayed_vendor, "Vendor")

                    vendor_input.on("blur", _save_vendor)
                    vendor_input.on("keydown.enter", _save_vendor)
                    if raw.get("vendor_from_filename"):
                        ui.label("Vendor suggested by the filename").classes("text-xs text-slate-500")
                    if doc.vendor_english:
                        def _toggle_vendor():
                            nonlocal displayed_vendor
                            if (vendor_input.value or "").strip() != displayed_vendor:
                                return
                            show_original = displayed_vendor != doc.vendor
                            displayed_vendor = doc.vendor if show_original else doc.vendor_english
                            vendor_input.set_value(displayed_vendor)
                            toggle.set_text("Show English" if show_original else "Show original")

                        with vendor_input.add_slot("append"):
                            toggle = ui.button("Show original").props("flat dense no-caps size=xs").classes(
                                "receipt-translation-toggle"
                            ).on("click.stop", _toggle_vendor)

                    with ui.row().classes("items-center gap-3 mt-2 w-full"):
                        if doc.total:
                            ui.label(doc.display_total).classes(
                                "text-xl font-bold text-slate-900"
                            )
                        date_input = ui.input(
                            label="Purchase date",
                            value=doc.date or "",
                            placeholder=doc.display_date if not doc.date and doc.display_date else "YYYY-MM-DD",
                        ).props("dense outlined").classes("flex-1").style(
                            "max-width:160px;font-size:0.85rem;"
                        )

                        def _save_date():
                            return _save_field("receipt_date", (date_input.value or "").strip(), doc.date, "Date")

                        date_input.on("blur", _save_date)
                        date_input.on("keydown.enter", _save_date)

                    if isinstance(literal := raw.get("printed_date"), str) and literal.strip() and literal != doc.date:
                        label = "First reading" if raw.get("date_from_enhanced_ocr") or raw.get("date_basis") else "Transcribed date"
                        reading = " ".join("".join(c if c.isprintable() else " " for c in literal[:160]).split())
                        ui.label(f"{label}: {reading}").classes("text-xs text-slate-500")
                    if raw.get("transaction_canceled"):
                        ui.label("Marked canceled. Check whether a charge posted before linking.").classes(
                            "text-xs font-semibold text-amber-700")
                    if raw.get("total_from_closeup"):
                        ui.label("Confirm the total and currency read from the close-up.").classes("text-xs text-slate-500")
                    if raw.get("date_source") == "seller_locale":
                        ui.label("Date order from the printed seller location or format").classes("text-xs text-slate-500")
                    if raw.get("date_source") == "transcription_unverified" or raw.get("date_month_day"):
                        ui.label(purchase_date_review_message(raw)).classes("text-xs text-slate-500")
                        if doc.date:
                            async def _confirm_date():
                                if (date_input.value or "").strip() == doc.date:
                                    await _save_field("receipt_date", doc.date, doc.date, "Date", confirm=True)

                            ui.button("Confirm date", on_click=_confirm_date).props("flat dense no-caps size=sm")
                    elif doc.analyzed and not doc.date and not raw.get("date_edited"):
                        message = "No purchase date verified."
                        if doc.photo_taken_date:
                            message += " The photo date can still help suggest a match."
                        ui.label(message).classes("text-xs text-slate-500")
                    if doc.photo_taken_date:
                        ui.label(f"Photo taken: {doc.photo_taken_date}").classes("text-xs text-slate-500")

                    with ui.row().classes("items-center gap-2 mt-3"):
                        if doc.confidence:
                            level = (
                                "high" if doc.confidence >= 0.85
                                else ("medium" if doc.confidence >= 0.6 else "low")
                            )
                            ui.html(_badge_html(level, doc.confidence))
                        if doc.used:
                            ui.html(
                                '<span style="display:inline-flex;align-items:center;gap:3px;'
                                'color:#15803d;font-size:0.75rem;font-weight:600">'
                                '<span class="material-icons" style="font-size:0.95rem">check_circle</span>'
                                'Used</span>'
                            )
                        if not doc.analyzed and not doc.used:
                            ui.html(
                                '<span class="confidence-badge badge-medium">Not Reviewed</span>'
                            )

                with ui.element("div").classes("detail-panel-body"):
                    if doc.analyzed:
                        ui.html(_receipt_scan_status_html(True)).classes("mb-2")
                    source = Path(doc.source_file)
                    if source.is_file():
                        if doc.is_image or source.suffix.lower() in RECEIPT_DOCUMENT_EXTENSIONS:
                            _render_document_preview(doc)
                        else:
                            with ui.element("div").style(
                                "height:100px;background:var(--bg-surface);border-radius:8px;"
                                "border:1px solid var(--border-default);display:flex;align-items:center;"
                                "justify-content:center;gap:8px;cursor:pointer;"
                            ).on("click", lambda _, d=doc: _open_receipt_viewer(d)):
                                ui.icon("picture_as_pdf").classes("text-2xl text-slate-400")
                                ui.label(doc.filename).classes("text-sm text-slate-500")

                    if not doc.analyzed:
                        with ui.element("div").style(
                            "margin-top:12px;padding:12px;background:#fef3c7;"
                            "border-radius:8px;border:1px solid #fde68a;"
                        ):
                            ui.label("This receipt has not been analyzed yet.").classes(
                                "text-xs text-amber-700"
                            )
                        return

                    if conflicts := receipt_scan_conflicts(raw):
                        ui.label(f"Conflicting scan evidence: {', '.join(conflicts)}").classes(
                            "text-sm font-semibold text-amber-600"
                        ).props("role=status")

                    # Amounts table
                    currency = doc.currency
                    subtotal = raw.get("subtotal")
                    tax = raw.get("tax")
                    est_usd = raw.get("estimated_usd_total")
                    fx_note = raw.get("estimated_usd_fx_note", "")
                    card_amt = raw.get("card_charged_amount")
                    card_cur = raw.get("card_charged_currency", "")
                    place = merchant_place(raw.get("merchant_location"))
                    city = ", ".join(place[key] for key in ("city", "region", "country") if key in place)

                    with ui.element("div").style("margin-top:16px"):
                        ui.label("Receipt Details").classes(
                            "text-xs font-semibold text-slate-400 tracking-wider mb-2"
                        )
                        with (
                            table_columns("receipt-details", "Receipt details", (
                                Column("field", "Field"), Column("value", "Value"),
                            )),
                            ui.element("div").classes("data-table-scroll"),
                            ui.element("table").classes("doc-detail-table"),
                        ):
                            with ui.element("thead"), ui.element("tr"):
                                for label in ("Field", "Value"):
                                    with ui.element("th"):
                                        ui.label(label)
                            with ui.element("tbody"):
                                if city:
                                    _detail_row("Store location", city)
                                if venue := place.get("venue"):
                                    _detail_row("Venue", venue)
                                unit = currency or ("Unconfirmed ($)" if doc.currency_symbol else "—")
                                if doc.raw_analysis.get("currency_inferred"):
                                    unit += " (inferred from printed locations, please verify)"
                                _detail_row("Currency", unit)
                                if doc.raw_analysis.get("items_incomplete"):
                                    _detail_row("Items", retry_notice(doc.raw_analysis.get("local_retry", "")))
                                if doc.raw_analysis.get("total_reconciled"):
                                    _detail_row("Total check", "Verify the tipped total against the original")
                                if subtotal is not None and str(subtotal).strip():
                                    _detail_row("Subtotal", f"{currency} {subtotal}")
                                if tax is not None and str(tax).strip():
                                    _detail_row("Tax", f"{currency} {tax}")
                                if doc.total:
                                    _detail_row("Total", doc.display_total)

                                is_foreign = currency and currency.upper() != "USD"

                                if card_amt and card_cur:
                                    _detail_row("Card Charged", f"{card_cur} {card_amt}")

                                if est_usd is not None and str(est_usd).strip() and is_foreign:
                                    _detail_row("Est. USD Total", f"${est_usd}")
                                if fx_note and is_foreign:
                                    _detail_row("FX Rate", str(fx_note))

                    # Line items
                    line_items = raw.get("line_items") or []
                    if line_items and isinstance(line_items, list) and len(line_items) > 0:
                        with ui.element("div").style("margin-top:16px"):
                            ui.label("Itemized Expenses").classes(
                                "text-xs font-semibold text-slate-400 tracking-wider mb-2"
                            )
                            is_foreign_items = bool(currency and currency.upper() != "USD")
                            item_columns = (Column("description", "Description"), Column("amount", "Amount"))
                            if is_foreign_items:
                                item_columns += (Column("usd", "USD"),)
                            with (
                                table_columns(
                                    "receipt-items-converted" if is_foreign_items else "receipt-items",
                                    "Itemized expenses", item_columns,
                                ),
                                ui.element("div").classes("data-table-scroll"),
                                ui.element("table").classes("doc-detail-table"),
                            ):
                                with ui.element("thead"):
                                    with ui.element("tr"):
                                        with ui.element("th"):
                                            ui.label("Description")
                                        with ui.element("th").style("text-align:right"):
                                            ui.label(currency or "Amount")
                                        if is_foreign_items:
                                            with ui.element("th").style("text-align:right"):
                                                ui.label("USD")
                                with ui.element("tbody"):
                                    for item in line_items:
                                        if not isinstance(item, dict):
                                            continue
                                        desc = str(item.get("description", "")).strip() or "—"
                                        amt = item.get("amount", "")
                                        item_cur = item.get("currency", currency) or currency
                                        est_usd_item = item.get("estimated_usd")
                                        with ui.element("tr"):
                                            with ui.element("td"):
                                                _scanned_text(desc, item.get("description_english"), "text-xs")
                                            with ui.element("td").style("text-align:right"):
                                                ui.label(
                                                    f"{item_cur} {amt}" if amt != "" else "—"
                                                ).classes("text-xs font-medium")
                                            if is_foreign_items:
                                                with ui.element("td").style("text-align:right"):
                                                    if est_usd_item is not None and str(est_usd_item).strip():
                                                        ui.label(f"${est_usd_item}").classes(
                                                            "text-xs text-slate-500"
                                                        )
                                                    else:
                                                        ui.label("—").classes("text-xs text-slate-300")

                    from receipt_ai import purchased_items
                    goods = purchased_items(raw.get("purchased_items"))
                    if goods:
                        with ui.element("div").classes("mt-4"):
                            ui.label("Items purchased").classes("text-xs font-semibold text-slate-400 mb-2")
                            for item in goods:
                                unit = item.get("currency") or doc.currency
                                parts = []
                                if "quantity" in item:
                                    parts.append(f'Qty {item["quantity"]}')
                                if "unit_price" in item:
                                    parts.append(f'{unit} {item["unit_price"]} each'.strip())
                                if "line_total" in item:
                                    parts.append(f'{unit} {item["line_total"]}'.strip())
                                ui.label(" · ".join([item["description"], *parts])).classes("text-xs")
                    facts = raw.get("purchase_facts")
                    if isinstance(facts, list) and facts:
                        translations = raw.get("purchase_fact_translations")
                        translations = translations if isinstance(translations, dict) else {}
                        with ui.element("div").classes("mt-4"):
                            ui.label("Purchase Details").classes(
                                "text-xs font-semibold text-slate-400 tracking-wider mb-2"
                            )
                            with ui.element("ul").classes("pl-4 list-disc"):
                                for fact in facts:
                                    if isinstance(fact, str) and fact:
                                        with ui.element("li"):
                                            _scanned_text(fact, translations.get(fact), "text-xs")

                    # Notes
                    notes = raw.get("notes") or doc.notes
                    if notes and str(notes).strip():
                        with ui.element("div").style(
                            "margin-top:16px;padding:12px;background:var(--bg-surface);"
                            "border-radius:8px;border:1px solid var(--border-subtle);"
                        ):
                            ui.label("Notes").classes(
                                "text-xs font-semibold text-slate-400 tracking-wider mb-1"
                            )
                            ui.label(str(notes)).classes("text-xs text-slate-600 leading-relaxed")

                # Actions
                with ui.element("div").classes("detail-panel-actions"):
                    with ui.row().classes("items-center gap-2 flex-wrap"):
                        ui.button(
                            "Open Viewer", icon="open_in_new",
                            on_click=lambda d=doc: _open_receipt_viewer(d),
                        ).props("no-caps outline size=sm").classes("action-btn")

                        if doc.scannable:
                            rescan = ui.button("Rescan", icon="refresh").props("no-caps outline size=sm").classes("action-btn")
                            _bind_receipt_ai_action(rescan, "this receipt", _make_rescan_single(doc.source_file))

        def _sync_doc_detail_rail():
            nonlocal shown_detail
            detail = receipt_snapshot.get(state["selected_doc"])
            if detail == shown_detail:
                return
            shown_detail = detail
            doc_detail_slot.clear()
            if detail is not None:
                with doc_detail_slot:
                    _render_doc_detail_content(detail)
            doc_detail_rail.set_visibility(detail is not None)

        async def _confirm_clear_selected_scans():
            paths = [path for path in displayed_paths
                     if path in state["selected"] and receipt_snapshot[path].analyzed]
            if not paths:
                ui.notify("No selected receipts have scan data to clear.", type="info")
                return
            await _confirm_clear_scan_data(paths)

        async def _confirm_clear_scan_data(paths: list[str] | None = None):
            busy_message = "Finish or stop the receipt scan before clearing scan data."
            if _receipt_work_running():
                ui.notify(busy_message, type="warning")
                return
            with ui.dialog().props('aria-label="Clear receipt scan data"') as dialog, ui.card().classes(
                "w-full max-w-lg gap-4 rounded-xl p-6"
            ):
                if paths is None:
                    title = "Clear all receipt scan data?"
                    scope = "all receipts, including those hidden by search"
                    button = "Clear All Scan Data"
                else:
                    title = "Clear selected scan data?"
                    scope = f"{len(paths)} selected receipt{'s' if len(paths) != 1 else ''}"
                    button = "Clear Selected Scan Data"
                ui.label(title).classes("text-lg font-bold")
                ui.label(
                    f"This removes extracted receipt details and any edits to them for {scope}. "
                    "This cannot be undone."
                ).classes("text-sm")
                ui.label(
                    "Receipt files, transaction matches, and report assignments will be kept. "
                    "Use Scan Unreviewed to scan active receipts again. Removed and submitted receipts are not rescanned."
                ).classes("text-sm")
                with ui.row().classes("w-full justify-end gap-2"):
                    ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("flat no-caps autofocus")
                    ui.button(button, on_click=lambda: dialog.submit(True)).props(
                        "no-caps unelevated color=negative"
                    ).classes("action-btn")
            try:
                confirmed = (await dialog) is True
            finally:
                dialog.delete()
            if not confirmed:
                return

            async with _documents_mutation_lock:
                if _receipt_work_running():
                    ui.notify(busy_message, type="warning")
                    return
                try:
                    cleared = await run.io_bound(svc.clear_receipt_analyses, paths)
                except (OSError, ValueError) as exc:
                    ui.notify(f"Could not clear receipt scan data: {exc}", type="negative")
                    return
            if cleared is None:
                return
            if cleared:
                ui.notify(
                    "Cleared all receipt scan data." if paths is None else "Cleared scan data for selected receipts.",
                    type="positive",
                )
            else:
                ui.notify("There is no receipt scan data to clear.", type="info")
            await _refresh_documents()

        def _confirm_remove_used(count: int):
            with ui.dialog() as dlg, ui.card().style("min-width:400px;border-radius:16px;padding:28px"):
                ui.label("Remove Used Documents").classes("text-lg font-bold text-slate-800 mb-2")
                ui.label(
                    f"This will remove {count} receipt{'s' if count != 1 else ''} that "
                    f"{'have' if count != 1 else 'has'} been attached to a submitted expense report. "
                    "The files stay on disk but will no longer appear here."
                ).classes("text-sm text-slate-600 mb-6")
                with ui.row().classes("items-center justify-end gap-3"):
                    ui.button("Cancel", on_click=dlg.close).props("flat no-caps")
                    async def _do_remove():
                        try:
                            async with _documents_mutation_lock:
                                removed = await run.io_bound(svc.remove_used_receipts)
                        except (OSError, ValueError) as exc:
                            ui.notify(f"Could not remove used receipts: {exc}", type="negative")
                            return
                        if removed is None:
                            return
                        dlg.close()
                        ui.notify(
                            f"Removed {removed} used receipt{'s' if removed != 1 else ''}",
                            type="positive",
                        )
                        await _refresh_documents()
                    ui.button(
                        f"Remove {count}",
                        icon="delete_sweep",
                        on_click=_do_remove,
                    ).props("color=negative no-caps unelevated").classes("action-btn")
            dlg.open()

        with header_container, ui.element("div").classes("page-hero-row"):
            with ui.element("div").classes("page-hero-title"), ui.column().classes("gap-0"):
                ui.html('<div class="section-title">Documents</div>')
                ui.html(
                    '<div class="section-subtitle" style="margin-bottom:0">'
                    "Shared library of imported receipts and their extracted data</div>"
                )
            with ui.element("div").classes("page-hero-actions"):
                clear_scans_button = ui.button(
                    "Clear Scan Data", icon="restart_alt", on_click=lambda: _confirm_clear_scan_data(),
                ).props("color=negative no-caps outline").classes("action-btn")
                remove_used_button = ui.button(
                    "Remove Used", icon="delete_sweep",
                    on_click=lambda: _confirm_remove_used(sum(r.used for r in receipt_snapshot.values())),
                ).props("color=negative no-caps unelevated").classes("action-btn")
                review_button = ui.button(
                    "Scan Unreviewed", icon="auto_fix_high",
                ).props("no-caps unelevated").classes("action-btn").style(
                    "background:#7c3aed !important;color:white !important"
                )
                _bind_receipt_ai_action(review_button, "Scan Unreviewed", _start_review)
                resume_rescan_button = ui.button(
                    "Resume Rescan", icon="refresh",
                ).props("color=primary no-caps outline").classes("action-btn")
                _bind_receipt_ai_action(resume_rescan_button, "Resume Rescan", _resume_rescan)
                ui.button("Add Files", icon="upload_file").props(
                    "color=primary no-caps unelevated"
                ).classes("action-btn").on("click", js_handler="() => window.eaReceiptImport.pickFiles()")

        with header_container:
            _render_unavailable_receipts()

        with search_container:
            with ui.element("div").style(
                "margin-bottom:12px;max-width:360px;"
            ):
                _search_input = ui.input(
                    placeholder="Search receipts…",
                    value=state["search"],
                ).props(
                    'dense outlined clearable debounce=120'
                ).classes("w-full").style(
                    "font-size:0.85rem;"
                )
                _search_input.props('prepend-inner-icon="search"')
                _search_input.on("update:model-value", _on_search)

        with results_container:
            with ui.element("div") as empty_receipts:
                if unavailable_only:
                    _empty_state("check_circle", "No unavailable receipts", "There are no unavailable entries in this view.")
                else:
                    _empty_state(
                        "description", "No receipts imported", "Drag receipts here, or use Add Files, to get started.",
                    )
            summary_slot = ui.element("div")
            column_layout = table_columns("documents", "Receipts", _DOCUMENT_COLUMNS, grid_inset=3)
        with column_layout, ui.element("div").props('role=region aria-label="Receipts table"'):
            selection_toolbar, selection_count, selection_actions = _table_selection_toolbar(
                "Document selection", _clear_selection,
            )
            with selection_actions:
                rescan_selection_button = ui.button(
                    "Rescan", icon="refresh", color=None,
                ).props('flat no-caps size=sm aria-label="Rescan selected"')
                _bind_receipt_ai_action(rescan_selection_button, "selected receipts", _confirm_rescan_selected)
                clear_selected_scans = ui.button(
                    "Clear Scan Data", icon="restart_alt", color=None, on_click=_confirm_clear_selected_scans,
                ).props('flat no-caps size=sm aria-label="Clear selected scan data"')
                ui.button(
                    "Remove", icon="delete_outline", color=None, on_click=_confirm_remove_selected,
                ).props('flat no-caps size=sm aria-label="Remove selected"').classes("selection-destructive")
            sort_labels: dict[str, tuple[str, ui.label]] = {}
            with (
                ui.element("div").classes("receipt-table-heading-scroll") as heading_scroll,
                ui.element("div").classes("receipt-grid receipt-list-header ea-column-head") as table_header,
            ):
                select_all = ui.checkbox(on_change=_toggle_select_all_docs).props(
                    'dense size=xs aria-label="Select all receipts"'
                )
                ui.element("div").props("data-ea-column=preview")
                for col, label, *_ in _DOCUMENT_COLUMNS[2:-1]:
                    element = ui.label(label).props(f"data-ea-column={col}").classes(
                        f"sortable-header receipt-{col}"
                    ).on("click", lambda _, c=col: _doc_toggle_sort(c))
                    sort_labels[col] = label, element
            with ui.element("div").classes("data-table-scroll").props(
                'tabindex=0 role=group aria-label="Receipt rows"'
            ) as rows_scroll:
                with ui.element("div").style("padding:40px 20px;text-align:center;") as no_matches:
                    ui.icon("search_off").classes("text-4xl text-slate-300 mb-2")
                    ui.label("No receipts match your search").classes("text-sm text-slate-400")
                rows_container = ui.element("div").classes("receipt-list-rows")

        # An overflow ancestor traps vertical sticky positioning, so sync the two horizontal scrollers.
        ui.run_javascript(f"""
            (() => {{
                const heading = getHtmlElement({heading_scroll.id});
                const rows = getHtmlElement({rows_scroll.id});
                const selectionSlot = getHtmlElement({selection_toolbar.id}).parentElement;
                for (const [source, target] of [[heading, rows], [rows, heading]]) {{
                    source.addEventListener("scroll", () => {{
                        if (target.scrollLeft !== source.scrollLeft) target.scrollLeft = source.scrollLeft;
                    }}, {{passive: true}});
                }}
                const syncToolbarHeight = () => heading.style.setProperty(
                    "--receipt-selection-height", `${{selectionSlot.getBoundingClientRect().height}}px`,
                );
                new ResizeObserver(syncToolbarHeight).observe(selectionSlot);
                syncToolbarHeight();
                heading.scrollLeft = rows.scrollLeft;
            }})();
        """)

        def _reveal_imports(e: events.GenericEventArguments) -> None:
            if not isinstance(e.args, list) or not all(isinstance(path, str) for path in e.args):
                ui.notify("Could not highlight imported receipts.", type="warning")
                return
            imported_paths.update(e.args)
            highlighted = []
            for path in displayed_paths:
                if path in imported_paths:
                    slot = row_slots[path]
                    slot.classes("receipt-import-highlight")
                    highlighted.append(slot.id)
            if len(highlighted) < len(imported_paths):
                ui.notify("Some imported receipts are not visible in this view.", type="warning")
            if highlighted:
                ui.run_javascript(
                    f"requestAnimationFrame(() => getHtmlElement({highlighted[0]})"
                    '?.scrollIntoView({block: "center", inline: "nearest"}))'
                )

        ui.on("receipt_imported", _reveal_imports)
        _render_documents()
        ui.run_javascript(_RECEIPT_LIST_PREVIEWS_JS.replace("__LIST_ID__", str(rows_container.id)))
        if initial_receipt:
            for path in displayed_paths:
                if _receipt_activity_key(path) == initial_receipt:
                    row, _ = row_selection_controls[path]
                    _select_doc(path)
                    if not receipt_snapshot[path].available:
                        ui.notify("The original receipt file is unavailable.", type="warning")
                    ui.run_javascript(
                        f"""requestAnimationFrame(() => {{
                            if (getComputedStyle(getHtmlElement({doc_detail_rail.id})).position === "sticky") {{
                                getHtmlElement({row.id})?.scrollIntoView({{block: "center", inline: "nearest"}});
                            }}
                        }})"""
                    )
                    break
            else:
                ui.notify("The receipt is no longer visible in this view.", type="warning")
        ui.run_javascript("window.eaReceiptImport.reveal()")


def _receipt_thumbnail(doc: ReceiptDoc) -> ui.element:
    suffix = Path(doc.source_file).suffix.lower()
    with ui.element("div").classes("receipt-thumbnail") as thumbnail:
        icon = "description" if suffix in HTML_RECEIPT_EXTENSIONS else "image" if doc.is_image else "picture_as_pdf"
        ui.icon(icon).classes("text-xl text-slate-400")
        if doc.available and (doc.is_image or suffix in RECEIPT_DOCUMENT_EXTENSIONS):
            url = _img_url(doc.source_file) if doc.is_image else _pdf_thumb_url(doc.source_file)
            image = ui.element("img").props(
                f'data-receipt-preview="{url}&thumbnail=true" decoding=async fetchpriority=low alt=""'
            )
            if doc.is_image and doc.rotation:
                image.style(f"transform:rotate({doc.rotation * 90}deg)")
    return thumbnail


def _receipt_scan_status_html(analyzed: bool, *, path: str = "") -> str:
    status = (
        '<span class="material-icons receipt-scan-check" role="img" '
        'aria-label="Scanned" title="Scanned">check_box</span>' if analyzed else
        '<span class="text-slate-500" role="img" aria-label="Not scanned" title="Not scanned">&mdash;</span>'
    )
    return _row_activity_html(f"receipt:{_receipt_activity_key(path)}", "Scanning", status) if path else status


_SCANNED_TEXT_CLICK = """
(event) => {
    const toggle = event.target.closest("button.receipt-translation-toggle");
    if (!toggle) {
        emit({shiftKey: event.shiftKey});
        return;
    }
    event.stopPropagation();
    const value = toggle.previousElementSibling;
    const alternate = toggle.dataset.alternate;
    toggle.dataset.alternate = value.textContent;
    value.textContent = alternate;
    value.title = alternate;
    toggle.textContent = toggle.textContent === "Show original" ? "Show English" : "Show original";
}
"""


def _scanned_text_html(original: str, english: str) -> str:
    if not english:
        return escape(original)
    translated = escape(english)
    return (
        '<span class="receipt-translation">'
        f'<span class="receipt-translation-value" title="{translated}" aria-live="polite">{translated}</span>'
        f'<button type="button" class="receipt-translation-toggle" data-alternate="{escape(original)}">'
        'Show original</button></span>'
    )


def _scanned_text(original: str, english: object, classes: str) -> None:
    if translation := english_translation(original, english):
        ui.html(_scanned_text_html(original, translation)).classes(classes).on(
            "click", js_handler=_SCANNED_TEXT_CLICK,
        )
    else:
        ui.label(original).classes(classes)


def _receipt_row(
    r: ReceiptDoc,
    *,
    scan_state: ReceiptScanState | None,
    selected: bool,
    focused: bool,
    on_row_click: Callable[[events.GenericEventArguments], None],
    on_remove: Callable[[], Awaitable[None]],
    on_rescan: Callable[[ReceiptMode | None], Awaitable[None]],
    on_checkbox: Callable[[events.GenericEventArguments], None],
) -> tuple[ui.element, ui.checkbox]:
    classes = (
        "receipt-grid receipt-card"
        + (" receipt-unavailable" if not r.available else "")
        + (" receipt-checked" if selected else "")
        + (" receipt-selected" if focused else "")
    )
    status_style = (
        "border-left-color:var(--badge-low-color);" if not r.available else
        "border-left-color:#16a34a;opacity:0.65;" if r.used else
        "border-left-color:#3b82f6;" if r.matched else ""
    )
    row_el = ui.element("div").classes(classes).style(status_style)
    with row_el:
        checkbox = ui.checkbox(value=selected).props("dense size=xs")
        checkbox.on(
            "update:model-value", on_checkbox,
            js_handler="(checked, event) => emit(checked, Boolean(event?.shiftKey))",
        )
        with ui.menu().props("context-menu") as menu:
            async def _remove_from_menu():
                menu.close()
                await on_remove()

            async def _rescan_from_menu(displayed_default: ReceiptMode | None):
                menu.close()
                await on_rescan(displayed_default)

            ui.menu_item("Remove", on_click=_remove_from_menu).props("dense").style("color:#dc2626")
            if r.scannable:
                rescan_item = None

                def _add_rescan_action() -> None:
                    nonlocal rescan_item
                    if rescan_item is None:
                        with menu:
                            rescan_item = ui.menu_item("Rescan receipt", auto_close=False).props("dense")
                            _bind_receipt_ai_action(rescan_item, "this receipt", _rescan_from_menu)

                menu.on("before-show", _add_rescan_action)

        _receipt_thumbnail(r).props("data-ea-column=preview").on("click", on_row_click, ["shiftKey"])
        ui.html(_receipt_cells_html(r, scan_state)).classes("receipt-cells").on(
            "click", on_row_click, ["shiftKey"], js_handler=_SCANNED_TEXT_CLICK if r.vendor_english else None,
        )
        ui.button(icon="close", on_click=on_remove).props(
            'flat dense round size=sm aria-label="Remove receipt"'
        ).classes("remove-doc").style("min-width:0;padding:2px")

    return row_el, checkbox


def _receipt_cells_html(r: ReceiptDoc, scan_state: ReceiptScanState | None) -> str:
    vendor = r.vendor or (
        "Unknown vendor" if r.analyzed or not r.available else "Submitted receipt" if r.used else "Not yet reviewed"
    )
    vendor_cls = "text-slate-800" if r.analyzed else "text-slate-400 italic"
    amount = (
        f'<span class="font-semibold text-slate-800 tabular-nums">{escape(r.display_total)}</span>'
        if r.total else '<span class="text-slate-300">&mdash;</span>'
    )
    date_label = escape(r.display_date) or "&mdash;"
    if r.raw_analysis.get("date_month_day"):
        note = "Year estimated" if r.date else "Year unknown"
        date_label += f'<div class="text-xs text-amber-700">{note}</div>'
    elif r.raw_analysis.get("date_basis") == "filename":
        date_label += '<div class="text-xs text-amber-700">From filename</div>'
    elif r.raw_analysis.get("date_basis") == "ride":
        date_label += '<div class="text-xs text-amber-700">Ride date</div>'
    elif r.raw_analysis.get("date_basis") == "invoice":
        date_label += '<div class="text-xs text-amber-700">Invoice date</div>'
    elif r.raw_analysis.get("date_basis") in ("photo_order", "payment_stamp", "document"):
        date_label += '<div class="text-xs text-amber-700">Check date</div>'
    parse = '<span class="text-sm text-slate-300">&mdash;</span>'
    if r.analyzed and r.confidence:
        level = "high" if r.confidence >= 0.85 else "medium" if r.confidence >= 0.6 else "low"
        parse = _badge_html(level, r.confidence)
    if not r.available:
        status, icon, colors = "Unavailable", "error", "background:var(--badge-low-bg);color:var(--badge-low-color)"
    elif r.used:
        count = len(r.used_by_line_ids)
        status = f"Used ({count})" if count > 1 else "Used"
        icon, colors = "check_circle", "background:#dcfce7;color:#15803d"
    elif scan_state == "scanning":
        status, icon, colors = "Scanning", "sync", "background:var(--bg-row-selected);color:var(--text-primary)"
    elif scan_state == "queued":
        status, icon, colors = "Queued", "schedule", "background:var(--badge-unmatched-bg);color:var(--text-body)"
    elif r.rescan_pending:
        status, icon, colors = "Rescan pending", "pending_actions", "background:var(--badge-medium-bg);color:var(--badge-medium-color)"
    elif not r.analyzed:
        status, icon, colors = "Not Reviewed", "hourglass_empty", "background:#fef3c7;color:#92400e"
    elif r.matched:
        count = len(r.matched_line_ids)
        status = f"Matched ({count})" if count > 1 else "Matched"
        icon, colors = "link", "background:#dbeafe;color:#1d4ed8"
    elif r.raw_analysis.get("transaction_canceled"):
        status, icon, colors = "Canceled", "block", "background:var(--badge-medium-bg);color:var(--badge-medium-color)"
    else:
        status, icon, colors = "Unmatched", "link_off", "background:var(--badge-unmatched-bg);color:var(--badge-unmatched-color)"
    scanned = _receipt_scan_status_html(r.analyzed) if r.available else "&mdash;"
    if r.scannable and scan_state:
        scanned = (scanned if r.analyzed else "") + _receipt_progress_icon(
            status, icon, active=scan_state == "scanning",
        )
    vendor_text = _scanned_text_html(vendor, r.vendor_english)
    return (
        f'<div class="receipt-scanned" data-ea-column="scanned">{scanned}</div>'
        '<div class="receipt-vendor" data-ea-column="vendor">'
        f'<div class="font-semibold text-sm {vendor_cls}">{vendor_text}</div>'
        f'<div class="text-xs text-slate-400">{escape(r.filename)}</div></div>'
        f'<div class="text-sm" data-ea-column="amount">{amount}</div>'
        f'<div class="text-sm text-slate-600" data-ea-column="date">{date_label}</div>'
        f'<div class="receipt-added text-sm text-slate-500" data-ea-column="added">'
        f'{escape(r.date_added) or "&mdash;"}</div>'
        '<div class="receipt-taken text-sm text-slate-500" title="Photo capture date" data-ea-column="taken">'
        f'{escape(r.photo_taken_date) or "&mdash;"}</div>'
        f'<div data-ea-column="parse">{parse}</div>'
        f'<div class="receipt-status" data-ea-column="status"><span class="receipt-status-badge" style="{colors}">'
        f'<span class="material-icons" aria-hidden="true">{icon}</span>{status}</span></div>'
    )


_VIEWER_JS = """
(function() {
    const ctr = document.getElementById("__CID__");
    if (!ctr) return;
    const img = ctr.querySelector("img");
    if (!img) return;

    let scale = 1, tx = 0, ty = 0;
    let dragging = false, sx = 0, sy = 0, stx = 0, sty = 0;
    const rot = __ROT__;

    function apply() {
        img.style.transform =
            "translate("+tx+"px,"+ty+"px) scale("+scale+") rotate("+rot+"deg)";
    }

    function fit(retries) {
        retries = retries || 0;
        const nw = img.naturalWidth, nh = img.naturalHeight;
        const cw = ctr.clientWidth, ch = ctr.clientHeight;
        if (!nw || !nh || cw < 50 || ch < 50) {
            if (retries < 300) {
                setTimeout(function() { fit(retries + 1); }, 20);
            } else {
                img.style.width = "100%"; img.style.height = "100%";
                img.style.objectFit = "contain";
                img.style.transform = rot ? "rotate("+rot+"deg)" : "";
            }
            return;
        }
        img.style.width = "auto"; img.style.height = "auto"; img.style.objectFit = "";
        const sw = (rot%180)!==0, ew = sw?nh:nw, eh = sw?nw:nh;
        scale = Math.min((cw-32)/ew, (ch-32)/eh);
        if (!isFinite(scale) || scale <= 0) scale = 1;
        /* Center the image accounting for rotation. With transform-origin 0 0 the
           image center (nw/2,nh/2) maps to scale*R*(center); place that at the
           container center so rotated receipts never land off screen. */
        const rad = rot * Math.PI / 180;
        const cosr = Math.cos(rad), sinr = Math.sin(rad);
        const cxr = scale * (nw/2 * cosr - nh/2 * sinr);
        const cyr = scale * (nw/2 * sinr + nh/2 * cosr);
        tx = cw/2 - cxr;
        ty = ch/2 - cyr;
        apply();
    }

    if (img.complete && img.naturalWidth) fit();
    else img.onload = function() { fit(); };

    /* Refit when container resizes (e.g. dialog open animation) */
    if (typeof ResizeObserver !== "undefined") {
        let prevW = 0, prevH = 0;
        new ResizeObserver(function() {
            const w = ctr.clientWidth, h = ctr.clientHeight;
            if (w >= 50 && h >= 50 && (w !== prevW || h !== prevH)) {
                prevW = w; prevH = h;
                fit();
            }
        }).observe(ctr);
    }

    ctr._vzoom = function(f) {
        const cw=ctr.clientWidth/2, ch=ctr.clientHeight/2;
        tx=cw-f*(cw-tx); ty=ch-f*(ch-ty); scale*=f; apply();
    };
    ctr._vreset = fit;

    ctr.addEventListener("wheel", function(e) {
        e.preventDefault();
        const r=ctr.getBoundingClientRect(), mx=e.clientX-r.left, my=e.clientY-r.top;
        const f = Math.exp(-e.deltaY * 0.0025);
        tx=mx-f*(mx-tx); ty=my-f*(my-ty); scale*=f; apply();
    }, {passive:false});

    ctr.addEventListener("mousedown", function(e) {
        if(e.button!==0)return; dragging=true;
        sx=e.clientX; sy=e.clientY; stx=tx; sty=ty;
        ctr.style.cursor="grabbing";
    });
    window.addEventListener("mousemove", function(e) {
        if(!dragging)return;
        tx=stx+(e.clientX-sx); ty=sty+(e.clientY-sy); apply();
    });
    window.addEventListener("mouseup", function() {
        dragging=false; ctr.style.cursor="grab";
    });
})();
"""

_CARD_ZOOM_JS = """
<script>
window.eaInstallReceiptPreview = function({currentTarget: ctr, target: img}, rotation) {
    if (img.tagName !== "IMG" || !img.naturalWidth || ctr.receiptPreview) return;

    let tx = 0, ty = 0, scale = 1, fitWidth = 0, fitHeight = 0;
    const center = {x: 0, y: 0};
    const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
    function apply() {
        const maxX = Math.max(0, (fitWidth * scale - ctr.clientWidth) / 2);
        const maxY = Math.max(0, (fitHeight * scale - ctr.clientHeight) / 2);
        tx = clamp(tx, -maxX, maxX);
        ty = clamp(ty, -maxY, maxY);
        img.style.transform = `translate(-50%, -50%) translate(${tx}px, ${ty}px)
            scale(${scale}) rotate(${rotation}deg)`;
    }

    function fitImage() {
        const w = ctr.clientWidth, h = ctr.clientHeight;
        if (!w || !h) return;
        const {naturalWidth: nw, naturalHeight: nh} = img;
        const [rw, rh] = rotation % 180 === 0 ? [nw, nh] : [nh, nw];
        const fit = Math.min(w / rw, h / rh);
        fitWidth = rw * fit;
        fitHeight = rh * fit;
        img.style.width = `${nw * fit}px`;
        img.style.height = `${nh * fit}px`;
        apply();
    }
    // Refit after the drawer lays out instead of measuring it at a fixed delay.
    const resize = new ResizeObserver(() => {
        if (ctr.isConnected) fitImage();
        else resize.disconnect();
    });
    resize.observe(ctr);
    fitImage();

    function position(e, fallback = center) {
        if (!Number.isFinite(e.clientX) || !Number.isFinite(e.clientY)) return fallback;
        const r = ctr.getBoundingClientRect();
        return {x: e.clientX - r.left - r.width / 2, y: e.clientY - r.top - r.height / 2};
    }
    function zoomAt(factor, from = center, to = from) {
        const next = clamp(scale * factor, 1, 20);
        tx = to.x - (from.x - tx) * next / scale;
        ty = to.y - (from.y - ty) * next / scale;
        scale = next;
        apply();
    }
    function panBy(dx, dy) {
        const oldX = tx, oldY = ty;
        tx += dx;
        ty += dy;
        apply();
        return tx !== oldX || ty !== oldY;
    }
    function reset() {
        tx = ty = 0;
        scale = 1;
        apply();
    }
    ctr.receiptPreview = {zoom: zoomAt, reset};

    const pointers = new Map();
    let wasDrag = false, mousePoint = center, gesture = null;
    ctr.addEventListener("wheel", e => {
        const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? ctr.clientHeight : 1;
        if (e.ctrlKey || e.metaKey) {
            e.preventDefault();
            if (!gesture) zoomAt(Math.exp(-e.deltaY * unit * 0.006), position(e));
        } else if (panBy(-e.deltaX * unit, -e.deltaY * unit)) {
            e.preventDefault();
        }
    }, {passive: false});

    // WKWebView exposes trackpad pinch as GestureEvent rather than Ctrl+wheel.
    ctr.addEventListener("gesturestart", e => {
        e.preventDefault();
        if (pointers.size) return;
        const p = position(e, mousePoint);
        const inside = Math.abs(p.x) <= ctr.clientWidth / 2 && Math.abs(p.y) <= ctr.clientHeight / 2;
        gesture = {scale: 1, anchor: inside ? p : mousePoint};
    });
    ctr.addEventListener("gesturechange", e => {
        e.preventDefault();
        if (!gesture || pointers.size || !Number.isFinite(e.scale) || e.scale <= 0) return;
        zoomAt(e.scale / gesture.scale, gesture.anchor);
        gesture.scale = e.scale;
    });
    ctr.addEventListener("gestureend", e => {
        e.preventDefault();
        gesture = null;
    });

    const distance = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);
    const midpoint = (a, b) => ({x: (a.x + b.x) / 2, y: (a.y + b.y) / 2});
    ctr.addEventListener("pointerdown", e => {
        if (e.button !== 0 || pointers.size === 2) return;
        wasDrag = pointers.size > 0;
        pointers.set(e.pointerId, position(e));
        ctr.setPointerCapture(e.pointerId);
    });
    ctr.addEventListener("pointermove", e => {
        const from = pointers.get(e.pointerId);
        const to = position(e);
        if (e.pointerType === "mouse") mousePoint = to;
        if (!from || (!wasDrag && distance(from, to) < 4)) return;
        wasDrag = true;
        ctr.dataset.panning = "";
        if (pointers.size === 1) {
            panBy(to.x - from.x, to.y - from.y);
        } else {
            const [, other] = [...pointers].find(([id]) => id !== e.pointerId);
            const previous = distance(from, other);
            if (previous > 0) zoomAt(distance(to, other) / previous, midpoint(from, other), midpoint(to, other));
        }
        pointers.set(e.pointerId, to);
    });
    for (const event of ["pointerup", "pointercancel", "lostpointercapture"]) {
        ctr.addEventListener(event, e => {
            pointers.delete(e.pointerId);
            if (!pointers.size) delete ctr.dataset.panning;
        });
    }
    ctr.addEventListener("click", e => {
        if (wasDrag) e.stopPropagation();
        wasDrag = false;
    }, true);
    ctr.addEventListener("dblclick", reset);
};
</script>
"""


def _render_card_preview(url: str, rotation: int, *, lazy: bool = False) -> ui.html:
    loading = "lazy" if lazy else "eager"
    return ui.html(
        f'<img class="pz-img" src="{escape(url)}" loading="{loading}" alt="Receipt preview" draggable="false">'
    ).classes("receipt-preview-viewport").on(
        "load.capture", js_handler=f"(event) => window.eaInstallReceiptPreview(event, {rotation})",
    )


def _render_match_preview(doc: ReceiptDoc, *, lazy: bool = False) -> None:
    """Show linked and suggested originals in the same inline viewer."""
    path = Path(doc.source_file).expanduser()
    if not path.is_file() or not (doc.is_image or path.suffix.lower() in RECEIPT_DOCUMENT_EXTENSIONS):
        ui.label(f"Preview unavailable for {doc.filename}").classes("text-sm text-slate-500")
        return
    url = _img_url(doc.source_file) if doc.is_image else _pdf_thumb_url(doc.source_file)
    rotation = doc.rotation * 90 if doc.is_image else 0

    def expand():
        _open_receipt_viewer(doc)

    with ui.element("div").classes("receipt-preview-frame match-receipt-preview mt-2"):
        _render_card_preview(url, rotation, lazy=lazy).on("click", expand)
        ui.button(icon="open_in_full", color=None, on_click=expand).props(
            'round dense size=sm aria-label="Open full receipt viewer" title="Open full receipt viewer"'
        ).classes("absolute bottom-2 right-2 bg-white text-slate-600")


def _render_document_preview(doc: ReceiptDoc) -> None:
    url = _img_url(doc.source_file) if doc.is_image else _pdf_thumb_url(doc.source_file)
    rotation = doc.rotation * 90 if doc.is_image else 0
    with ui.element("div").classes("receipt-preview-frame").style("height:200px"):
        preview = _render_card_preview(url, rotation)
        with ui.row().classes("receipt-preview-tools"):
            for icon, label, action in (
                ("remove", "Zoom out", "zoom(1 / 1.2)"),
                ("add", "Zoom in", "zoom(1.2)"),
                ("fit_screen", "Fit receipt", "reset()"),
            ):
                ui.button(icon=icon).props(f'flat dense size=sm aria-label="{label}" title="{label}"').on(
                    "click",
                    js_handler=f"() => getHtmlElement({preview.id})?.receiptPreview?.{action}",
                )
            ui.button(icon="open_in_full", on_click=lambda: _open_receipt_viewer(doc)).props(
                'flat dense size=sm aria-label="Open full receipt viewer" title="Open full receipt viewer"'
            )


def _open_receipt_viewer(doc: ReceiptDoc):
    source = Path(doc.source_file)
    rotation = doc.rotation * 90 if doc.is_image else 0

    with ui.dialog().props("maximized") as dlg, ui.card().classes("w-full h-full").style(
        "display:flex;flex-direction:column;overflow:hidden"
    ):
        # Toolbar
        with ui.row().classes("items-center justify-between w-full px-4 py-3 bg-slate-50").style(
            "flex-shrink:0;border-bottom:1px solid var(--border-default)"
        ):
            _scanned_text(doc.vendor or doc.filename, doc.vendor_english, "text-lg font-semibold text-slate-800")
            with ui.row().classes("items-center gap-2"):
                if doc.total:
                    ui.label(doc.display_total).classes("text-sm font-medium text-slate-600")
                if doc.date:
                    ui.label(doc.date).classes("text-sm text-slate-500")
                ui.button(icon="close", on_click=dlg.close).props("flat round dense size=sm")

        if source.is_file() and source.suffix.lower() in HTML_RECEIPT_EXTENSIONS:
            with ui.scroll_area().classes("w-full grow").style("min-height:0"):
                preview = ui.label("Loading HTML receipt...").classes("w-full p-6").style(
                    "white-space:pre-wrap;overflow-wrap:anywhere"
                )

            async def _load_html_preview() -> None:
                try:
                    text = await run.io_bound(read_html_receipt_text, source)
                except (OSError, ValueError) as exc:
                    text = f"Could not preview HTML receipt: {exc}"
                if not preview.is_deleted:
                    preview.set_text(text)

            dlg.on("show", _load_html_preview)
        elif doc.is_image and source.is_file():
            img_src = _img_url(doc.source_file)
            container_id = f"rv{id(doc)}"

            with ui.element("div").style("flex:1 1 0;min-height:0;position:relative;width:100%"):
                ui.html(
                    f'<div id="{container_id}" style="position:absolute;top:0;left:0;right:0;bottom:0;overflow:hidden;'
                    f'cursor:grab;background:var(--bg-surface);">'
                    f'<img src="{img_src}" style="transform-origin:0 0;position:absolute;'
                    f'top:0;left:0;width:100%;height:100%;object-fit:contain;'
                    f'user-select:none;pointer-events:none;" />'
                    f'</div>'
                ).style("position:absolute;top:0;left:0;right:0;bottom:0")

                with ui.row().style(
                    "position:absolute;top:8px;left:8px;z-index:10;gap:4px;"
                ):
                    zoom_in_btn = ui.button(icon="zoom_in").props("flat round dense size=sm outline")
                    zoom_out_btn = ui.button(icon="zoom_out").props("flat round dense size=sm outline")
                    fit_btn = ui.button(icon="fit_screen").props("flat round dense size=sm outline")

            js = _VIEWER_JS.replace("__CID__", container_id).replace("__ROT__", str(rotation))

            zoom_in_btn.on("click", lambda: ui.run_javascript(
                f'document.getElementById("{container_id}")?._vzoom(1.2)'
            ))
            zoom_out_btn.on("click", lambda: ui.run_javascript(
                f'document.getElementById("{container_id}")?._vzoom(1/1.2)'
            ))
            fit_btn.on("click", lambda: ui.run_javascript(
                f'document.getElementById("{container_id}")?._vreset()'
            ))

            async def _init_viewer():
                await ui.run_javascript(js)

            dlg.on("show", _init_viewer)
        elif source.is_file() and source.suffix.lower() == ".pdf":
            img_src = _pdf_thumb_url(doc.source_file)
            container_id = f"rv{id(doc)}"

            with ui.element("div").style("flex:1 1 0;min-height:0;position:relative;width:100%"):
                ui.html(
                    f'<div id="{container_id}" style="position:absolute;top:0;left:0;right:0;bottom:0;overflow:hidden;'
                    f'cursor:grab;background:var(--bg-surface);">'
                    f'<img src="{img_src}" style="transform-origin:0 0;position:absolute;'
                    f'top:0;left:0;width:100%;height:100%;object-fit:contain;'
                    f'user-select:none;pointer-events:none;" />'
                    f'</div>'
                ).style("position:absolute;top:0;left:0;right:0;bottom:0")

                with ui.row().style(
                    "position:absolute;top:8px;left:8px;z-index:10;gap:4px;"
                ):
                    zoom_in_btn = ui.button(icon="zoom_in").props("flat round dense size=sm outline")
                    zoom_out_btn = ui.button(icon="zoom_out").props("flat round dense size=sm outline")
                    fit_btn = ui.button(icon="fit_screen").props("flat round dense size=sm outline")

            js = _VIEWER_JS.replace("__CID__", container_id).replace("__ROT__", "0")

            zoom_in_btn.on("click", lambda: ui.run_javascript(
                f'document.getElementById("{container_id}")?._vzoom(1.2)'
            ))
            zoom_out_btn.on("click", lambda: ui.run_javascript(
                f'document.getElementById("{container_id}")?._vzoom(1/1.2)'
            ))
            fit_btn.on("click", lambda: ui.run_javascript(
                f'document.getElementById("{container_id}")?._vreset()'
            ))

            async def _init_viewer():
                await ui.run_javascript(js)

            dlg.on("show", _init_viewer)
        else:
            with ui.element("div").classes("text-center py-20").style("flex:1 1 0"):
                ui.icon("picture_as_pdf").classes("text-6xl text-slate-400")
                ui.label(doc.filename).classes("mt-4 text-slate-600")

        if doc.raw_analysis:
            import json as _json
            raw_json = _json.dumps(doc.raw_analysis, indent=2, ensure_ascii=False)
            with ui.expansion("LLM Response", icon="smart_toy").classes("w-full").style(
                "flex-shrink:0;border-top:1px solid var(--border-default)"
            ).props("dense header-class='text-xs font-semibold text-slate-500 bg-slate-50 px-6 py-1'"):
                ui.html(
                    f'<pre style="margin:0;padding:12px 24px;font-size:0.78rem;line-height:1.5;'
                    f'color:var(--text-body);background:var(--bg-surface);overflow-x:auto;white-space:pre-wrap;'
                    f'word-break:break-word;max-height:300px;overflow-y:auto">'
                    f'{escape(raw_json)}</pre>'
                )
        elif doc.notes:
            with ui.element("div").classes("px-6 py-4 bg-slate-50 border-t").style("flex-shrink:0"):
                ui.label("Notes").classes("text-xs font-semibold text-slate-500 mb-1")
                ui.label(doc.notes).classes("text-sm text-slate-600")
    dlg.open()


def _empty_state(icon: str, title: str, desc: str):
    ui.html(
        f'<div class="empty-state">'
        f'<div class="icon"><span class="material-icons">{icon}</span></div>'
        f'<div class="title">{title}</div>'
        f'<div class="desc">{desc}</div></div>'
    )


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------

_SCRAPE_TASK = "Scrape Transactions"
_SCRAPE_OPENING = "Opening Chromium for Oracle"
_SCRAPE_SIGN_IN = "Waiting for Oracle sign-in"
_SCRAPE_IMPORTING = "Scraping Oracle transactions"
_SCRAPE_WINDOW_HELP = "If you can't see the window, select Chrome or Chromium in the Dock or taskbar."
_SCRAPE_FEEDBACK = {
    _SCRAPE_OPENING: (
        "Chromium opens in a separate window and can take a minute to appear. "
        "A bouncing or flashing icon is normal while it starts. Sign in there when prompted. "
        + _SCRAPE_WINDOW_HELP
    ),
    _SCRAPE_SIGN_IN: (
        "Sign in to Oracle in Chromium if prompted, including any two-factor verification. "
        "The scrape continues automatically after sign-in. " + _SCRAPE_WINDOW_HELP
    ),
    _SCRAPE_IMPORTING: "You're signed in. Keep Chromium open while the app reads your transactions.",
}

_SCRAPE_WINDOW_BOUNDS_JS = """() => {
    const {screenX: appX, screenY: appY, outerWidth: appWidth, outerHeight: appHeight} = window;
    let {availLeft: x, availTop: y, availWidth: w, availHeight: h} = window.screen;
    const appFrame = [appX, appY, appWidth, appHeight].every(Number.isFinite) && appWidth > 0 && appHeight > 0;
    const appCenterX = appX + appWidth / 2;
    const appCenterY = appY + appHeight / 2;
    if (![x, y, w, h].every(Number.isFinite) || (appFrame &&
        (appCenterX < x || appCenterX >= x + w || appCenterY < y || appCenterY >= y + h))) {
        // Some browsers omit the display origin. Stay within the app window instead.
        if (!appFrame) { emit(null); return; }
        [x, y, w, h] = [appX, appY, appWidth, appHeight];
    }
    const gap = 12;
    const width = Math.min(w - gap * 2, 960, Math.max(640, Math.round(w * 0.56)));
    const height = Math.min(h - gap * 2, 800);
    if (width < 320 || height < 240) { emit(null); return; }
    const rightOfApp = appX + appWidth + gap;
    const leftOfApp = appX - width - gap;
    const left = appFrame && rightOfApp + width <= x + w - gap ? rightOfApp
        : appFrame && leftOfApp >= x + gap ? leftOfApp : x + w - width - gap;
    emit({left: Math.round(left), top: Math.round(y + (h - height) / 2), width, height});
}"""


_TRANSACTION_COLUMNS = (
    Column("select", width=40), Column("merchant", "Merchant", 128, 2), Column("date", "Date", 100),
    Column("amount", "Amount", 120), Column("match", "Match", 120), Column("report", "Report", 160),
    Column("type", "Type", 100), Column("approved", "Approved", 40),
)


@ui.page("/transactions")
def page_transactions(request: Request):
    report_filter_id = (request.query_params.get("report") or "").strip()
    report_select = page_frame("Transactions", report_filter_id)

    with ui.element("div").classes("page-container"):

        all_txns = svc.get_transactions()
        groups = svc.get_expense_report_groups()

        state: dict[str, Any] = {
            "selected": set(),
            "selection_anchor": None,
            "scrape_review": request.query_params.get("scrape_review") == "1",
            "status_filter": "all",
            "report_filter": "__unassigned__" if report_filter_id == "__uncategorized__" else (report_filter_id if report_filter_id else "__all__"),
            "sort_col": None,
            "sort_asc": True,
            "search": "",
        }

        def _update_scrape_feedback():
            activity = activity_log.get_state()
            active = activity["active_task"] == _SCRAPE_TASK
            with _task_lock:
                pause = _oracle_pause
            paused = pause is not None and pause[0] == _SCRAPE_TASK and not pause[2].done()
            phase = activity["progress_label"] or _SCRAPE_OPENING
            scrape_button.set_enabled(not active)
            scrape_feedback.visible = active and not paused
            if active and not paused:
                scrape_title.set_text(phase)
                scrape_detail.set_text(_SCRAPE_FEEDBACK[phase])
                show_chromium.visible = phase == _SCRAPE_SIGN_IN

        def _show_scrape_browser():
            with _task_lock:
                task = _running_tasks.get(_SCRAPE_TASK, {})
                window = task.get("browser_window") if task.get("running") else None
            if isinstance(window, BrowserWindow) and activity_log.get_state()["progress_label"] == _SCRAPE_SIGN_IN:
                window.focus_requested.set()
            else:
                ui.notify("The Oracle sign-in window is no longer waiting for input.", type="info")

        # ---- Header with title + scrape button + report management ----
        with ui.element("div").classes("page-hero-row"):
            with ui.element("div").classes("page-hero-title"):
                with ui.column().classes("gap-0"):
                    ui.html('<div class="section-title">Transactions</div>')
                    ui.html(
                        '<div class="section-subtitle" style="margin-bottom:0">'
                        "Scraped from Oracle expense portal — organize into expense reports</div>"
                    )
            with ui.element("div").classes("page-hero-actions column-end is-stack"):
                async def _start_scrape(e: events.GenericEventArguments):
                    confirm_legacy_scope = svc.scrape_needs_scope_confirmation()
                    details = (
                        f"Chromium can take a minute to open. {_SCRAPE_WINDOW_HELP} "
                        "The app reads card transactions without saving the Scrape report, then cancels it. "
                        "Existing transactions, receipt matches and report assignments are kept. "
                        "This import does not send data to AI. If you later use Receipt AI to match "
                        "transactions, do not include confidential or proprietary information."
                    )
                    if confirm_legacy_scope:
                        details += (
                            " Your previous import was not linked to an Oracle account. "
                            "Continue only if it belongs to the Oracle account and responsibility you will use now."
                        )

                    def _run_after_notice():
                        window = BrowserWindow(BrowserWindowBounds.from_client(e.args))

                        def _scrape(on_status, on_recovery):
                            def _status(message: str) -> None:
                                if message.startswith("[LOGIN_REQUIRED]"):
                                    activity_log.set_progress(None, _SCRAPE_SIGN_IN)
                                elif message.startswith("[AUTOMATING]"):
                                    activity_log.set_progress(None, _SCRAPE_IMPORTING)
                                on_status(message)

                            activity_log.set_progress(None, _SCRAPE_OPENING)
                            if window.bounds is None:
                                on_status("Could not determine the app's display; Chromium will use its default placement.")
                            return svc.run_scrape(
                                on_status=_status, on_recovery=on_recovery, browser_window=window,
                                confirm_legacy_scope=confirm_legacy_scope,
                            )

                        def _on_scrape_done(result: dict[str, int]):
                            total, new = result["after"], result["new"]
                            preserved = result["before"]
                            missing, uncertain = result.get("not_seen", 0), result["ambiguous"]
                            with ui.dialog().props("persistent") as done_dlg, ui.card().style(
                                "min-width:380px;max-width:460px;border-radius:14px;padding:24px 28px"
                            ):
                                with ui.row().classes("items-center gap-3 w-full mb-3"):
                                    ui.icon("check_circle").classes("text-green-500").style("font-size:1.6rem")
                                    ui.label("Scrape Complete").classes("text-lg font-bold text-slate-800")
                                with ui.element("div").style(
                                    "background:#f0fdf4;border:1px solid #bbf7d0;border-radius:10px;"
                                    "padding:16px 20px;margin-bottom:4px"
                                ):
                                    with ui.row().classes("items-center gap-3"):
                                        ui.html(
                                            f'<span style="font-size:1.8rem;font-weight:700;color:#16a34a">{total}</span>'
                                        )
                                        ui.label(
                                            f"saved transaction{'s' if total != 1 else ''}"
                                        ).style("color:#15803d;font-size:0.9rem")
                                    ui.label(
                                        f"{preserved} preserved · {new} added"
                                    ).style("color:#64748b;font-size:0.82rem;margin-top:4px")
                                    if missing or uncertain:
                                        ui.label(f"{result['scraped']} seen in Oracle").classes("text-sm text-slate-600")
                                    if missing:
                                        ui.label(
                                            f"{missing} not seen on this scrape. Check your saved reports in Oracle."
                                        ).classes("text-sm text-amber-700 mt-2")
                                    if uncertain:
                                        ui.label(
                                            f"Oracle showed fewer identical charges. All {uncertain} entries in "
                                            "the affected groups were kept for review."
                                        ).classes("text-sm text-amber-700 mt-2")
                                with ui.row().classes("items-center justify-end gap-2 w-full mt-3"):
                                    def _close_and_reload():
                                        done_dlg.close()
                                        ui.navigate.to("/transactions", new_tab=False)
                                    if missing or uncertain:
                                        ui.link("Review transactions", "/transactions?scrape_review=1")
                                    ui.button("OK", on_click=_close_and_reload).props(
                                        "no-caps unelevated color=primary"
                                    ).classes("action-btn")
                            done_dlg.open()

                        worker = _run_background(
                            _SCRAPE_TASK,
                            _scrape,
                            "Transaction scrape complete.",
                            on_done=_on_scrape_done,
                            oracle=True,
                            target=_activity_target("/transactions", report_filter_id),
                            browser_window=window,
                        )
                        if worker is not None:
                            _update_scrape_feedback()

                    if await _confirm_oracle_vpn("scrape transactions from Oracle", details=details):
                        _run_after_notice()

                scrape_button = ui.button(_SCRAPE_TASK, icon="cloud_download").props(
                    "no-caps unelevated color=primary"
                ).classes("action-btn").on("click", _start_scrape, js_handler=_SCRAPE_WINDOW_BOUNDS_JS)
                with ui.element("div").style(
                    "border-radius:10px;padding:12px 16px;background:var(--bg-surface);"
                    "border:1px solid var(--border-default);display:flex;align-items:center;gap:10px"
                ):
                    ui.icon("vpn_lock").classes("text-xl text-amber-600")
                    with ui.column().classes("gap-0"):
                        ui.label("VPN Required").classes(
                            "font-semibold text-slate-700 text-xs"
                        )
                        ui.label(
                            "Turn VPN on before scraping."
                        ).classes("text-xs text-slate-400")

        with ui.row().classes("w-full items-start gap-3 rounded-xl p-4").style(
            "background:var(--bg-surface);border:1px solid var(--border-default)"
        ) as scrape_feedback:
            ui.spinner(size="sm").classes("mt-1 shrink-0").props("aria-hidden=true")
            with ui.column().classes("flex-1 gap-2 min-w-0"):
                with ui.column().classes("gap-1").props('role=status aria-live="polite" aria-atomic=true'):
                    scrape_title = ui.label("").classes("font-semibold").style("color:var(--text-primary)")
                    scrape_detail = ui.label("").classes("text-sm").style("color:var(--text-body)")
                show_chromium = ui.button(
                    "Show Chromium", icon="open_in_new", on_click=_show_scrape_browser
                ).props("outline no-caps")
        _update_scrape_feedback()
        ui.timer(0.35, _update_scrape_feedback)

        if not all_txns:
            _empty_state(
                "receipt_long",
                "No transactions loaded",
                "Click Scrape Transactions above to load credit card rows from Oracle.",
            )
            return

        def _on_txn_search(e):
            state["search"] = e.args or ""
            _render_table()

        search_container = ui.element("div")
        with table_columns("transactions", "Transactions", _TRANSACTION_COLUMNS, grid_inset=40):
            table_container = ui.element("div")

        def _refresh_all():
            nonlocal all_txns, groups
            all_txns = svc.get_transactions()
            groups = svc.get_expense_report_groups()
            if report_select is not None:
                report_select.set_options(_report_header_options(groups, all_txns))
            _clear_selection()

        def _filtered_txns() -> list[TransactionRow]:
            visible = [t for t in all_txns if t.scrape_issue or not state["scrape_review"]]
            rf = state["report_filter"]
            if rf == "__unassigned__":
                visible = [t for t in visible if not t.report_id]
            elif rf != "__all__":
                visible = [t for t in visible if t.report_id == rf]
            sf = state["status_filter"]
            if sf != "all":
                visible = [t for t in visible if t.match_status == sf]
            _q = state.get("search", "").strip().lower()
            if _q:
                def _txn_matches(t: TransactionRow) -> bool:
                    haystack = " ".join([
                        t.merchant, t.date, str(t.amount),
                        t.report_name or "", t.expense_type or "",
                        t.match_status, t.currency or "",
                    ]).lower()
                    return _q in haystack
                visible = [t for t in visible if _txn_matches(t)]
            col = state["sort_col"]
            if col:
                key_funcs = {
                    "merchant": lambda t: t.merchant.lower(),
                    "date": lambda t: _parse_date_sort_key(t.date),
                    "amount": lambda t: _safe_amount_float(t.amount),
                    "match": lambda t: t.match_confidence,
                    "report": lambda t: (t.report_name or "").lower(),
                    "type": lambda t: (t.expense_type or "").lower(),
                }
                fn = key_funcs.get(col)
                if fn:
                    visible.sort(key=fn, reverse=not state["sort_asc"])
            return visible

        def _change_report_inline(line_id: str, target_id: str):
            if target_id == "__new__":
                _open_create_report_dialog(preselected_line_ids=[line_id])
                return
            report_id = None if target_id == "__unassigned__" else target_id
            svc.assign_transactions_to_report([line_id], report_id)
            target_name = "Unassigned"
            if report_id:
                grp = next((g for g in groups if g.id == report_id), None)
                if grp:
                    target_name = grp.name
            ui.notify(f"Assigned to {target_name}", type="positive")
            _refresh_all()

        def _txn_toggle_sort(col: str):
            if state["sort_col"] == col:
                state["sort_asc"] = not state["sort_asc"]
            else:
                state["sort_col"] = col
                state["sort_asc"] = True
            _render_table()

        def _render_table():
            table_container.clear()
            visible = _filtered_txns()
            selected: set[str] = state["selected"]
            selected.intersection_update(t.line_id for t in visible)
            if state["selection_anchor"] not in selected:
                state["selection_anchor"] = None
            row_controls: dict[str, tuple[ui.element, ui.checkbox]] = {}

            def _select_all_value() -> bool | None:
                if not selected:
                    return False
                return True if len(selected) == len(row_controls) else None

            def _sync_selection():
                _sync_grid_selection(row_controls, selected)
                select_all.set_value(_select_all_value())
                _set_table_selection(selection_toolbar, selection_count, len(selected))

            def _clear_visible_selection():
                selected.clear()
                state["selection_anchor"] = None
                _sync_selection()

            def _toggle_select_all(e):
                if e.value == _select_all_value():
                    return
                if e.value:
                    selected.update(row_controls)
                    state["selection_anchor"] = None
                    _sync_selection()
                else:
                    _clear_visible_selection()

            def _toggle_select(e: events.GenericEventArguments, line_id: str):
                checked, shift = e.args
                anchor: str | None = state["selection_anchor"]
                if shift and anchor in row_controls:
                    line_ids = list(row_controls)
                    lo, hi = sorted((line_ids.index(anchor), line_ids.index(line_id)))
                    selected.update(line_ids[lo : hi + 1])
                elif checked:
                    selected.add(line_id)
                    state["selection_anchor"] = line_id
                else:
                    selected.discard(line_id)
                    if anchor == line_id:
                        state["selection_anchor"] = None
                _sync_selection()

            with table_container:
                total_count = len(list(all_txns))
                filtered_count = len(visible)
                _q = state.get("search", "").strip()

                # Summary strip with count + badges (Documents style)
                with ui.row().classes("items-center gap-4 mb-5"):
                    count_text = (
                        f"{filtered_count} of {total_count} transaction{'s' if total_count != 1 else ''}"
                        if _q or state["status_filter"] != "all" or state["report_filter"] != "__all__"
                        else f"{total_count} transaction{'s' if total_count != 1 else ''}"
                    )
                    ui.label(count_text).classes("text-sm font-semibold text-slate-600")

                    total_amt = sum(
                        _safe_amount_float(t.amount) for t in visible
                    )
                    if total_amt:
                        ui.label(f"·  Total: ${total_amt:,.2f}").classes(
                            "text-sm text-slate-400"
                        )

                    n_high = sum(1 for t in visible if t.match_status == "high")
                    if n_high:
                        ui.html(
                            f'<span class="confidence-badge badge-high">'
                            f'{n_high} high</span>'
                        )
                    n_medium = sum(1 for t in visible if t.match_status == "medium")
                    if n_medium:
                        ui.html(
                            f'<span class="confidence-badge badge-medium">'
                            f'{n_medium} medium</span>'
                        )
                    n_low = sum(1 for t in visible if t.match_status == "low")
                    if n_low:
                        ui.html(
                            f'<span class="confidence-badge badge-low">'
                            f'{n_low} low</span>'
                        )
                    n_unmatched = sum(1 for t in visible if t.match_status == "unmatched")
                    if n_unmatched:
                        ui.html(
                            f'<span class="confidence-badge badge-unmatched">'
                            f'{n_unmatched} unmatched</span>'
                        )

                # Filter row: report dropdown + status chips
                with ui.row().classes("items-center gap-2 mb-4 flex-wrap"):
                    report_options: dict[str, str] = {"__all__": "All Reports", "__unassigned__": "Unassigned"}
                    for g in groups:
                        report_options[g.id] = g.name
                    ui.select(
                        options=report_options,
                        value=state["report_filter"],
                        on_change=lambda e: _apply_report_filter(e.value),
                    ).props("dense outlined").style("min-width:170px").classes("text-sm")

                    if state["scrape_review"] or any(t.scrape_issue for t in all_txns):
                        def review_scrape(e):
                            state["scrape_review"] = e.value
                            _clear_selection()

                        ui.checkbox("Check in Oracle", value=state["scrape_review"], on_change=review_scrape)
                    ui.element("div").style("flex:1")

                    for fval, flabel in [
                        ("all", "All"),
                        ("unmatched", "Unmatched"),
                        ("low", "Low"),
                        ("medium", "Medium"),
                        ("high", "High"),
                    ]:
                        is_active = state["status_filter"] == fval
                        btn = ui.button(
                            flabel,
                            on_click=lambda _, f=fval: _apply_status_filter(f),
                        ).props(
                            ("no-caps unelevated size=sm" if is_active else "no-caps flat size=sm")
                            + (" color=primary" if is_active else "")
                        ).classes("text-xs")

                if not visible:
                    _empty_state(
                        "filter_list",
                        "No matching transactions",
                        "Try a different filter or scrape new transactions.",
                    )
                    return

                selection_toolbar, selection_count = _build_transaction_actions(_clear_visible_selection)

                report_select_options: dict[str, str] = {"__unassigned__": "—"}
                for g in groups:
                    report_select_options[g.id] = g.name
                report_select_options["__new__"] = "+ New Report"

                with ui.element("div").classes("data-table-scroll").props(
                    'tabindex=0 role=region aria-label="Transactions table"'
                ).style(
                    "background:var(--bg-card);border-radius:12px;box-shadow:0 1px 3px rgba(0,0,0,0.08)"
                ):
                    with ui.element("div").classes("txn-grid ea-column-head").style(
                        "gap:0;padding:12px 20px;background:var(--bg-surface);border-bottom:1px solid var(--border-default);"
                        "font-size:0.75rem;font-weight:600;text-transform:uppercase;"
                        "letter-spacing:0.05em;color:var(--text-muted);"
                    ):
                        select_all = ui.checkbox(on_change=_toggle_select_all).props(
                            'dense aria-label="Select all transactions"'
                        ).style("margin:0;padding:0")
                        sc, sa = state["sort_col"], state["sort_asc"]
                        for col_key, col_label, *_ in _TRANSACTION_COLUMNS[1:-1]:
                            ui.label(f"{col_label}{_sort_arrow(sc, sa, col_key)}").props(
                                f"data-ea-column={col_key}"
                            ).classes("sortable-header").on(
                                "click", lambda _, c=col_key: _txn_toggle_sort(c),
                            )
                        ui.element("div").props("data-ea-column=approved")

                    for t in visible:
                        with ui.element("div").classes("txn-grid").style(
                            "gap:0;padding:10px 20px;border-bottom:1px solid var(--border-subtle);"
                            "align-items:center;font-size:0.875rem;color:var(--text-secondary);"
                            "transition:background 0.1s;"
                        ) as row:
                            checkbox = ui.checkbox().props("dense").style("margin:0;padding:0")
                            row_controls[t.line_id] = row, checkbox
                            # Quasar includes the initiating mouse or keyboard event after the new value.
                            checkbox.on(
                                "update:model-value",
                                lambda e, lid=t.line_id: _toggle_select(e, lid),
                                js_handler="(checked, event) => emit(checked, Boolean(event?.shiftKey))",
                            )
                            with ui.element("div").props("data-ea-column=merchant"):
                                ui.label(t.merchant).classes("font-semibold text-slate-800 text-sm").style(
                                    "white-space:nowrap;overflow:hidden;text-overflow:ellipsis"
                                )
                                if t.scrape_issue:
                                    reason = ("Fewer identical charges" if t.scrape_issue == "fewer_copies"
                                              else "Not seen on last scrape")
                                    ui.label(reason).classes("text-xs text-amber-700").tooltip(
                                        "Check Oracle for a saved or submitted report. Your matches are preserved."
                                    )
                            ui.label(t.date).props("data-ea-column=date").classes("text-sm text-slate-600")
                            with ui.element("div").props("data-ea-column=amount").style(
                                "font-variant-numeric:tabular-nums"
                            ):
                                ui.label(t.amount).classes("text-sm font-medium")
                                if t.currency and t.currency != "USD":
                                    ui.label(t.currency).classes("text-xs text-slate-400")
                            ui.html(_matching_badge_html(t)).props("data-ea-column=match")
                            with ui.element("div").props("data-ea-column=report"):
                                current_val = t.report_id if t.report_id else "__unassigned__"
                                ui.select(
                                    options=report_select_options,
                                    value=current_val,
                                    on_change=lambda e, lid=t.line_id: _change_report_inline(lid, e.value),
                                ).props("dense borderless").style(
                                    "width:100%;font-size:0.8rem"
                                ).classes("report-inline-select")
                            with ui.element("div").props("data-ea-column=type"):
                                if t.expense_type:
                                    ui.label(t.expense_type).classes("text-xs text-slate-600").style(
                                        "white-space:nowrap;overflow:hidden;text-overflow:ellipsis"
                                    )
                                else:
                                    ui.label("—").classes("text-xs text-slate-300")
                            with ui.element("div").props("data-ea-column=approved"):
                                if t.approved:
                                    ui.icon("verified").classes("text-green-600 text-base")

            _sync_selection()

        def _apply_status_filter(f: str):
            state["status_filter"] = f
            _clear_selection()

        def _apply_report_filter(f: str):
            state["report_filter"] = f
            _clear_selection()

        def _build_transaction_actions(clear: Callable[[], None]) -> tuple[ui.element, ui.label]:
            toolbar, count, actions = _table_selection_toolbar("Transaction selection", clear)
            move_options = {"__unassigned__": "Unassigned", **{g.id: g.name for g in groups}, "__new__": "+ New Report"}

            def assign(e):
                if e.value is not None:
                    assignment.set_value(None)
                    _do_move(e.value)

            with actions:
                assignment = ui.select(
                    options=move_options, label="Assign to...", on_change=assign,
                ).props("dense outlined").style("min-width:180px")
                ui.button(
                    "Delete",
                    icon="delete_outline",
                    color=None,
                    on_click=_confirm_delete_selected,
                ).props('flat no-caps size=sm aria-label="Delete selected"').classes("selection-destructive")
            return toolbar, count

        def _do_move(target_id: str):
            if not state["selected"]:
                return
            line_ids = list(state["selected"])
            if target_id == "__new__":
                _open_create_report_dialog(preselected_line_ids=line_ids)
                return
            report_id = None if target_id == "__unassigned__" else target_id
            svc.assign_transactions_to_report(line_ids, report_id)
            target_name = "Unassigned"
            if report_id:
                grp = next((g for g in groups if g.id == report_id), None)
                if grp:
                    target_name = grp.name
            ui.notify(
                f"Assigned {len(line_ids)} transaction{'s' if len(line_ids) != 1 else ''} to {target_name}",
                type="positive",
            )
            _refresh_all()

        def _confirm_delete_selected():
            line_ids = list(state["selected"])
            n = len(line_ids)
            if not n:
                return
            with ui.dialog() as dlg, ui.card().style(
                "min-width:400px;border-radius:16px;padding:28px"
            ):
                ui.label("Delete Transactions").classes(
                    "text-lg font-bold text-slate-800 mb-2"
                )
                ui.label(
                    f"Delete {n} transaction{'s' if n != 1 else ''}? "
                    "This also removes any associated matches and approvals."
                ).classes("text-sm text-slate-600 mb-6")
                with ui.row().classes("items-center justify-end gap-3"):
                    ui.button("Cancel", on_click=dlg.close).props("flat no-caps")

                    def _do_delete():
                        removed = svc.delete_transactions(line_ids)
                        state["selected"] = set()
                        dlg.close()
                        ui.notify(
                            f"Deleted {removed} transaction{'s' if removed != 1 else ''}",
                            type="positive",
                        )
                        _refresh_all()

                    ui.button(
                        f"Delete {n}", icon="delete_outline", on_click=_do_delete,
                    ).props("color=negative no-caps unelevated").classes("action-btn")
            dlg.open()

        def _clear_selection():
            state["selected"] = set()
            state["selection_anchor"] = None
            _render_table()

        def _open_create_report_dialog(preselected_line_ids: list[str] | None = None):
            with ui.dialog() as dlg, ui.card().style(
                "min-width:400px;border-radius:16px;padding:28px"
            ):
                ui.label("Create Expense Report").classes(
                    "text-lg font-bold text-slate-800 mb-2"
                )
                n = len(preselected_line_ids) if preselected_line_ids else 0
                subtitle = "Give this report a descriptive name (e.g., 'March Travel', 'Q1 Client Meals')."
                if n:
                    subtitle += f" {n} transaction{'s' if n != 1 else ''} will be assigned."
                ui.label(subtitle).classes("text-sm text-slate-600 mb-4")
                name_input = ui.input(
                    label="Report name", placeholder="e.g., March Travel"
                ).props("outlined dense").classes("w-full mb-4")
                with ui.row().classes("items-center justify-end gap-3"):
                    ui.button("Cancel", on_click=dlg.close).props("flat no-caps")

                    def _do_create():
                        name = name_input.value.strip() if name_input.value else ""
                        if not name:
                            ui.notify("Please enter a name", type="warning")
                            return
                        new_group = svc.create_expense_report_group(name)
                        if preselected_line_ids:
                            svc.assign_transactions_to_report(preselected_line_ids, new_group.id)
                        dlg.close()
                        ui.notify(f"Created report: {name}", type="positive")
                        _refresh_all()

                    ui.button("Create", icon="add", on_click=_do_create).props(
                        "color=primary no-caps unelevated"
                    ).classes("action-btn")
            dlg.open()

        def _open_rename_dialog(grp: ExpenseReportGroup):
            with ui.dialog() as dlg, ui.card().style(
                "min-width:400px;border-radius:16px;padding:28px"
            ):
                ui.label("Rename Report").classes(
                    "text-lg font-bold text-slate-800 mb-4"
                )
                name_input = ui.input(
                    label="Report name", value=grp.name
                ).props("outlined dense").classes("w-full mb-4")
                with ui.row().classes("items-center justify-end gap-3"):
                    ui.button("Cancel", on_click=dlg.close).props("flat no-caps")

                    def _do_rename():
                        name = name_input.value.strip() if name_input.value else ""
                        if not name:
                            ui.notify("Please enter a name", type="warning")
                            return
                        svc.rename_expense_report_group(grp.id, name)
                        dlg.close()
                        ui.notify(f"Renamed to: {name}", type="positive")
                        _refresh_all()

                    ui.button("Rename", on_click=_do_rename).props(
                        "color=primary no-caps unelevated"
                    ).classes("action-btn")
            dlg.open()

        def _open_delete_dialog(grp: ExpenseReportGroup):
            with ui.dialog() as dlg, ui.card().style(
                "min-width:400px;border-radius:16px;padding:28px"
            ):
                ui.label("Delete Report").classes(
                    "text-lg font-bold text-slate-800 mb-2"
                )
                n = len(grp.line_ids)
                ui.label(
                    f"Delete \"{grp.name}\"? "
                    f"{'Its' if n else 'No'} "
                    f"{n} transaction{'s' if n != 1 else ''} "
                    f"{'will become' if n else 'to become'} unassigned."
                ).classes("text-sm text-slate-600 mb-6")
                with ui.row().classes("items-center justify-end gap-3"):
                    ui.button("Cancel", on_click=dlg.close).props("flat no-caps")

                    def _do_delete():
                        svc.delete_expense_report_group(grp.id)
                        dlg.close()
                        ui.notify(f"Deleted: {grp.name}", type="positive")
                        if state["report_filter"] == grp.id:
                            state["report_filter"] = "__all__"
                        _refresh_all()

                    ui.button("Delete", icon="delete", on_click=_do_delete).props(
                        "color=negative no-caps unelevated"
                    ).classes("action-btn")
            dlg.open()

        # ---- Search input ----
        with search_container:
            with ui.element("div").style(
                "margin-bottom:12px;max-width:360px;"
            ):
                _txn_search_input = ui.input(
                    placeholder="Search transactions\u2026",
                    value=state["search"],
                ).props(
                    'dense outlined clearable'
                ).classes("w-full").style(
                    "font-size:0.85rem;"
                )
                _txn_search_input.props('prepend-inner-icon="search"')
                _txn_search_input.on("update:model-value", _on_txn_search)

        # ---- Table + action bar ----
        _render_table()


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# ---------------------------------------------------------------------------
# Matching — master-detail table layout
# ---------------------------------------------------------------------------

_MATCH_COLUMNS = (
    Column("select", width=28), Column("activity", width=24), Column("merchant", "Merchant", 112, 1.5),
    Column("date", "Date", 92, .8), Column("amount", "Amount (USD)", 112, .8),
    Column("currency", "Currency", 132, 1), Column("match", "Match", 102, 1),
    Column("type", "Type", 88, 1), Column("description", "Description", 148, 2),
    Column("receipt", "Receipt", 152, 1.5), Column("missing", "Receipt missing", 32),
)


_MATCH_VIEWPORT_JS = """
(() => {
    const table = getHtmlElement(__TABLE_ID__);
    const rows = getHtmlElement(__ROWS_ID__);
    const detail = getHtmlElement(__DETAIL_ID__);
    const toolbar = getHtmlElement(__TOOLBAR_ID__);
    const header = document.querySelector(".report-header-bar");
    const footer = document.querySelector(".activity-footer");
    let view;

    function remember() {
        const top = Math.max(header.getBoundingClientRect().bottom,
            toolbar.classList.contains("table-selection-empty") ? 0 : toolbar.getBoundingClientRect().bottom);
        const bottom = footer?.getBoundingClientRect().top ?? window.innerHeight;
        const anchors = [];
        // Find the visible rows without measuring the entire list on every scroll.
        let lo = 0, hi = rows.children.length;
        while (lo < hi) {
            const mid = (lo + hi) >> 1;
            if (rows.children[mid].getBoundingClientRect().bottom <= top) lo = mid + 1;
            else hi = mid;
        }
        if (window.scrollY > 0) {
            for (let i = lo; i < rows.children.length; i++) {
                const row = rows.children[i];
                const y = row.getBoundingClientRect().top;
                if (y >= bottom) break;
                anchors.push({row, y});
            }
        }
        view = {anchors, y: window.scrollY, x: table.scrollLeft, detailY: detail.scrollTop};
    }

    window.addEventListener("scroll", remember, {passive: true});
    window.addEventListener("resize", remember);
    document.addEventListener("click", remember, {capture: true});
    document.addEventListener("keydown", event => {
        if (event.key === "a" || event.key === "r") remember();
    }, {capture: true});
    table.addEventListener("scroll", () => { view.x = table.scrollLeft; }, {passive: true});
    detail.addEventListener("scroll", () => { view.detailY = detail.scrollTop; }, {passive: true});

    // Vue applies the row changes as a batch. Restore against the first surviving
    // visible row before paint, even if the action removed a row from the filter.
    new MutationObserver(() => {
        const change = table.dataset.matchViewport;
        if (!change.startsWith("order-")) {
            const anchor = view.anchors.find(({row}) => row.parentElement === rows);
            const y = anchor ? window.scrollY + anchor.row.getBoundingClientRect().top - anchor.y : view.y;
            if (Math.abs(window.scrollY - y) > 0.5) window.scrollTo(window.scrollX, y);
            if (table.scrollLeft !== view.x) table.scrollLeft = view.x;
            if (change.startsWith("detail-") && detail.scrollTop !== view.detailY) detail.scrollTop = view.detailY;
        }
        remember();
    }).observe(table, {attributes: true, attributeFilter: ["data-match-viewport"]});
    remember();
})();
"""


@ui.page("/matching")
def page_matching(request: Request):
    report_filter_id: str = ""
    initial_filter: str = "all"
    initial_line_id: str = ""
    try:
        report_filter_id = (request.query_params.get("report") or "").strip()
        initial_filter = (request.query_params.get("filter") or "all").strip().lower()
        initial_line_id = (request.query_params.get("line") or "").strip()
    except Exception:
        pass
    if initial_filter not in {"all", "review", "not_scanned", "missing", "unmatched", "high", "approved"}:
        initial_filter = "all"
    report_filter_name: str = ""
    if report_filter_id == "__uncategorized__":
        report_filter_name = "Uncategorized"
    elif report_filter_id:
        for g in svc.get_expense_report_groups():
            if g.id == report_filter_id:
                report_filter_name = g.name
                break
        else:
            report_filter_id = ""
    report_select = page_frame("Matching", report_filter_id)
    ui.add_head_html(_CARD_ZOOM_JS)

    def _report_queue() -> list[MatchReviewItem]:
        items = svc.get_match_review_queue()
        if report_filter_id == "__uncategorized__":
            return [q for q in items if not q.transaction.report_id]
        if report_filter_id:
            return [q for q in items if q.transaction.report_id == report_filter_id]
        return items

    queue = _report_queue()
    total = len(queue)

    if total == 0:
        with ui.element("div").classes("page-container"):
            if report_filter_id and report_filter_name:
                _empty_state(
                    "compare_arrows",
                    f"No transactions in '{report_filter_name}'",
                    "This report has no transactions assigned yet." if report_filter_id != "__uncategorized__" else "All transactions have been assigned to a report.",
                )
                with ui.element("div").classes("text-center mt-4"):
                    ui.button(
                        "Show All Transactions",
                        on_click=lambda: ui.navigate.to("/matching"),
                    ).props("no-caps outlined").classes("action-btn")
            else:
                _empty_state("compare_arrows", "No transactions to match", "Load transactions and receipts first.")
        return

    page, match_detail_rail, match_detail_slot = _detail_rail(
        "Match details", on_close=lambda: _clear_match_selection(), can_widen=True,
    )

    with page:

        state: dict[str, Any] = {
            "selected_lid": initial_line_id or None,
            "selected_lids": {initial_line_id} if initial_line_id else set(),
            "selection_anchor": initial_line_id or None,
            "filter": initial_filter,
            "sort_col": None,
            "sort_asc": True,
            "search": "",
        }

        detail_drafts: dict[str, dict[str, str]] = {}
        receipt_picker: ui.dialog | None = None

        # --- Header row ---
        with ui.element("div").classes("page-hero-row"):
            with ui.element("div").classes("page-hero-title"):
                with ui.column().classes("gap-0"):
                    ui.html('<div class="section-title">Matching</div>')
                    ui.html(
                        '<div class="section-subtitle" style="margin-bottom:0">'
                        "Review receipt matches for every line item</div>"
                    )
            with ui.element("div").classes("page-hero-actions"):
                def _do_approve_all():
                    count = svc.approve_all_high_confidence()
                    if count:
                        ui.notify(f"Approved {count} high-confidence matches", type="positive")
                    else:
                        ui.notify("No new high-confidence matches to approve", type="info")
                    _refresh_matches()

                approve_all_btn = ui.button(
                    "Accept All High",
                    on_click=_do_approve_all,
                ).props("color=positive no-caps unelevated size=sm").classes("action-btn")

                auto_match_button = ui.button(
                    "Run Auto-Match",
                    icon="auto_fix_high",
                ).props("no-caps outline size=sm").classes("action-btn")
                _bind_receipt_ai_action(
                    auto_match_button, "Auto-Match",
                    lambda mode: _start_auto_match(
                        report_id=report_filter_id, displayed_default=mode,
                        visible_ids=_auto_match_ids(_filtered_queue()),
                    ),
                )

        def _on_match_search(e):
            state["search"] = e.args or ""
            _render_all(reorder=True)

        def _needs_receipt_link(item: MatchReviewItem) -> bool:
            return item.receipt is None and not item.transaction.receipt_missing

        # --- Search input ---
        match_search_container = ui.element("div")
        with match_search_container:
            with ui.element("div").style(
                "margin-bottom:12px;max-width:360px;"
            ):
                _match_search_input = ui.input(
                    placeholder="Search matches\u2026",
                    value=state["search"],
                ).props(
                    'dense outlined clearable'
                ).classes("w-full").style(
                    "font-size:0.85rem;"
                )
                _match_search_input.props('prepend-inner-icon="search"')
                _match_search_input.on("update:model-value", _on_match_search)

        # --- Summary strip ---
        n_review = sum(1 for q in queue if q.transaction.match_status in ("unmatched", "low", "medium"))
        n_high = sum(1 for q in queue if q.display_status == "high")
        n_approved = sum(1 for q in queue if q.transaction.approved)
        n_unmatched = sum(1 for q in queue if q.display_status == "unmatched")
        n_missing = sum(1 for q in queue if _needs_receipt_link(q))
        row_slots: dict[str, ui.element] = {}
        row_items: dict[str, MatchReviewItem] = {}
        row_approval_icons: dict[str, ui.element] = {}
        row_activity: dict[str, ui.html] = {}
        row_amount_cells: dict[str, tuple[ui.label, ui.label]] = {}
        row_selection_controls: dict[str, tuple[ui.element, ui.checkbox]] = {}
        displayed_lids: list[str] = []
        shown_detail: MatchReviewItem | None = None
        detail_approval_update: Callable[[bool], None] | None = None
        viewport_revision = 0
        reference_rates: UsdReferenceRates | None = None
        rates_status: Literal["idle", "loading", "ready", "unavailable"] = "idle"
        display_amounts: dict[str, MatchAmount] = {}

        def _refresh_queue():
            nonlocal queue, total, n_review, n_high, n_approved, n_unmatched, n_missing
            fresh = {q.transaction.line_id: q for q in _report_queue()}
            # Merge by identity rather than adopting the service's new confidence order.
            queue = [fresh.pop(lid) for q in queue if (lid := q.transaction.line_id) in fresh]
            queue.extend(fresh.values())
            total = len(queue)
            n_review = sum(1 for q in queue if q.transaction.match_status in ("unmatched", "low", "medium"))
            n_high = sum(1 for q in queue if q.display_status == "high")
            n_approved = sum(1 for q in queue if q.transaction.approved)
            n_unmatched = sum(1 for q in queue if q.display_status == "unmatched")
            n_missing = sum(1 for q in queue if _needs_receipt_link(q))

        def _same_match_contents(previous: MatchReviewItem, item: MatchReviewItem) -> bool:
            return (
                replace(previous.transaction, approved=item.transaction.approved) == item.transaction
                and previous.receipt == item.receipt
                and previous.alternatives == item.alternatives
            )

        with ui.row().classes("items-center gap-4 mb-5"):
            total_label = ui.label().classes("text-sm font-semibold text-slate-600")
            amount_label = ui.label().classes("text-sm text-slate-400")
            approved_badge = ui.label().classes("confidence-badge badge-high")
            high_badge = ui.label().style(
                "padding:2px 8px;border-radius:12px;background:#dbeafe;"
                "color:#1d4ed8;font-size:0.7rem;font-weight:600"
            )
            review_badge = ui.label().classes("confidence-badge badge-medium")
            unmatched_badge = ui.label().classes("confidence-badge badge-unmatched")
        with ui.row().classes("items-center gap-3 w-full mb-4"):
            with ui.element("div").classes("review-progress").style("flex:1"):
                progress = ui.element("div").classes("review-progress-fill")
            approval_count = ui.label().classes("text-sm font-medium text-slate-500")

        async def _load_matching_rates() -> None:
            nonlocal reference_rates, rates_status
            try:
                reference_rates = await run.io_bound(load_usd_reference_rates, date.today())
            except ReferenceRatesUnavailable as exc:
                rates_status = "unavailable"
                logging.getLogger(__name__).warning("Could not load Matching exchange rates: %s", exc.__cause__ or exc)
            else:
                if reference_rates is None:
                    return
                rates_status = "ready"
            if not layout_container.is_deleted:
                _render_all()

        def _matching_total_text(items: list[MatchReviewItem]) -> str:
            nonlocal rates_status
            amounts = [display_amounts[item.transaction.line_id] for item in items]
            total_amt = sum((amount.usd for amount in amounts if amount.usd is not None), Decimal(0))
            estimated = any(amount.status in ("estimated", "mileage_estimate") for amount in amounts)
            missing = sum(amount.status == "unavailable" for amount in amounts)
            waiting = sum(amount.status == "pending" for amount in amounts)
            if waiting and rates_status == "idle":
                rates_status = "loading"
                ui.timer(0, _load_matching_rates, once=True)
            if items and waiting + missing == len(items):
                text = "· USD total: loading exchange rates" if waiting else "· USD total unavailable"
            else:
                label = "Estimated USD total" if estimated else "USD total"
                text = f"· {label}: {format_usd(total_amt)}"
                if waiting:
                    text += f" ({waiting} awaiting exchange rates)"
            if missing:
                text += f" ({missing} without USD amounts)"
            return text

        def _auto_match_ids(items: list[MatchReviewItem]) -> list[str]:
            return [item.transaction.line_id for item in items if item.transaction.auto_match_eligible]

        def _update_summary(items: list[MatchReviewItem]):
            high_count = sum(
                1 for q in queue if q.transaction.match_status == "high" and not q.transaction.approved
            )
            approve_all_btn.set_text(f"Accept All High ({high_count})")
            approve_all_btn.set_visibility(high_count > 0)
            match_count = len(_auto_match_ids(items))
            auto_match_button.set_text(f"Run Auto-Match ({match_count:,})")
            auto_match_button.set_enabled(match_count > 0)
            count = len(items)
            shown = str(count) if count == total else f"{count} of {total}"
            total_label.set_text(f"{shown} transaction{'s' if total != 1 else ''}")
            amount_label.set_text(_matching_total_text(items))
            for label, count, text in (
                (approved_badge, n_approved, "approved"), (high_badge, n_high, "high"),
                (review_badge, n_review, "needs review"), (unmatched_badge, n_unmatched, "unmatched"),
            ):
                label.set_text(f"{count} {text}")
                label.set_visibility(bool(count))
            progress.style(f"width:{int(n_approved * 100 / total) if total else 0}%")
            approval_count.set_text(f"{n_approved}/{total} approved")

        filter_buttons: dict[str, tuple[str, ui.button]] = {}
        with ui.row().classes("items-center gap-2 mb-5"):
            for key, label in (
                ("all", "All"), ("review", "Needs Review"), ("not_scanned", "Not Scanned"),
                ("missing", "No Receipt Link"), ("unmatched", "Unmatched"),
                ("high", "High Confidence"), ("approved", "Approved"),
            ):
                button = ui.button(on_click=lambda _, f=key: _set_filter(f)).props("no-caps size=sm").classes("text-xs")
                filter_buttons[key] = label, button

        column_layout = table_columns("matching", "Matches", _MATCH_COLUMNS, grid_inset=24)

        def _filtered_queue():
            f = state["filter"]
            if f == "all":
                result = list(queue)
            elif f == "review":
                result = [q for q in queue if q.transaction.match_status in ("unmatched", "low", "medium")]
            elif f == "not_scanned":
                result = [q for q in queue if q.transaction.match_status == "not_scanned"]
            elif f == "high":
                result = [q for q in queue if q.display_status == "high"]
            elif f == "approved":
                result = [q for q in queue if q.transaction.approved]
            elif f == "missing":
                result = [q for q in queue if _needs_receipt_link(q)]
            elif f == "unmatched":
                result = [q for q in queue if q.display_status == "unmatched"]
            else:
                result = list(queue)
            _q = state.get("search", "").strip().lower()
            if _q:
                def _item_matches(item: MatchReviewItem) -> bool:
                    t = item.transaction
                    r = item.display_receipt
                    haystack = " ".join([
                        t.merchant, t.date, t.amount, t.currency,
                        t.expense_type or "", t.rich_description, item.display_status.replace("_", " "),
                        f"{t.manual_draft.kind} {t.manual_draft.description}" if t.manual_draft else "",
                        "suggested" if item.alternatives else "",
                        " ".join((r.vendor, r.vendor_english, r.filename)) if r else "",
                    ]).lower()
                    return _q in haystack
                result = [q for q in result if _item_matches(q)]
            return result

        sort_keys: dict[str, Callable[[MatchReviewItem], str | tuple[float, str]]] = {
            "merchant": lambda q: q.transaction.merchant.lower(),
            "date": lambda q: _parse_date_sort_key(q.transaction.date),
            "currency": lambda q: display_amounts[q.transaction.line_id].currency,
            "match": lambda q: (
                (q.suggestion_score / 100 if q.suggestion_score is not None else q.transaction.match_confidence),
                q.display_status,
            ),
            "type": lambda q: (q.transaction.expense_type or "").lower(),
            "description": lambda q: (
                draft.description if (draft := q.transaction.manual_draft) else q.transaction.rich_description
            ).lower(),
            "receipt": lambda q: (r.display_vendor or r.filename).lower() if (r := q.display_receipt) else "",
        }

        def _set_filter(f: str):
            state["filter"] = f
            state["selected_lids"].clear()
            _render_all(reorder=True)

        def _sorted_matches(items: list[MatchReviewItem], col: str, ascending: bool) -> list[MatchReviewItem]:
            if col == "amount":
                def usd_key(item: MatchReviewItem) -> tuple[bool, Decimal]:
                    value = display_amounts[item.transaction.line_id].usd
                    if value is None:
                        return True, Decimal(0)
                    return False, value if ascending else value.copy_negate()

                return sorted(items, key=usd_key)
            return sorted(items, key=sort_keys[col], reverse=not ascending)

        def _match_toggle_sort(col: str):
            nonlocal queue
            if col == "amount" and any(
                display_amounts[item.transaction.line_id].status == "pending" for item in _filtered_queue()
            ):
                ui.notify("Wait for exchange rates to load before sorting by USD amount.", type="info")
                return
            if state["sort_col"] == col:
                state["sort_asc"] = not state["sort_asc"]
            else:
                state["sort_col"] = col
                state["sort_asc"] = col != "amount"
            queue = _sorted_matches(queue, col, state["sort_asc"])
            _render_all(reorder=True)

        def _render_all(*, reorder: bool = False):
            today = date.today()
            display_amounts.clear()
            for item in queue:
                t = item.transaction
                amount = matching_amount(
                    t.amount, t.currency, t.date, today=today, rates=reference_rates,
                    rates_unavailable=rates_status == "unavailable",
                )
                if t.manual_draft and t.manual_draft.kind == "mileage" and amount.status == "posted":
                    amount = replace(amount, status="mileage_estimate")
                display_amounts[t.line_id] = amount
            items = _filtered_queue()
            if (col := state["sort_col"]) is not None and items != _sorted_matches(items, col, state["sort_asc"]):
                state["sort_col"] = None
            _update_summary(items)
            _update_filter_chips()
            _render_table(items)
            _sync_match_selection(keep_position=not reorder)

        def _select_all_value() -> bool | None:
            selected = state["selected_lids"]
            if not selected:
                return False
            return True if len(selected) == len(row_selection_controls) else None

        def _sync_match_selection(*, keep_position: bool = True):
            nonlocal shown_detail, detail_approval_update, viewport_revision
            selected: set[str] = state["selected_lids"]
            selected.intersection_update(row_selection_controls)
            if state["selection_anchor"] not in selected:
                state["selection_anchor"] = None
            if len(selected) != 1 or state["selected_lid"] not in selected:
                state["selected_lid"] = None
            _sync_grid_selection(row_selection_controls, selected)
            _set_table_selection(selection_toolbar, selection_count, len(selected))
            select_all.set_value(_select_all_value())

            item = row_items.get(state["selected_lid"])
            same_line = item is not None and shown_detail is not None and (
                item.transaction.line_id == shown_detail.transaction.line_id
            )
            if item != shown_detail:
                if item is not None and shown_detail is not None and _same_match_contents(shown_detail, item):
                    if detail_approval_update is not None:
                        detail_approval_update(item.transaction.approved)
                else:
                    detail_approval_update = None
                    match_detail_slot.clear()
                    if item is not None:
                        with match_detail_slot:
                            detail_approval_update = _render_detail(item)
                shown_detail = item
                match_detail_rail.set_visibility(item is not None)

            viewport_revision += 1
            mode = "order" if not keep_position else "detail" if same_line else "list"
            layout_container.props(f"data-match-viewport={mode}-{viewport_revision}")

        def _refresh_matches():
            previous = queue
            _refresh_queue()
            if queue != previous:
                _render_all()

        def _accept_match(item: MatchReviewItem) -> None:
            lid = item.transaction.line_id
            source = item.receipt.source_file if item.receipt else None
            try:
                if source is None:
                    svc.approve_matches([lid], displayed_receipts={lid: None})
                else:
                    svc.approve_match(lid, expected_receipt=source)
            except OSError as exc:
                ui.notify(f"Could not approve this item: {exc}", type="negative")
                return
            _refresh_matches()
            if any(
                q.transaction.line_id == lid and q.transaction.approved
                and (q.transaction.matched_receipt == source if source is not None else q.transaction.receipt_missing)
                for q in queue
            ):
                ui.notify("Match accepted" if source is not None else "Item approved without a receipt", type="positive")
            elif source is None:
                ui.notify("Could not approve this item. Check that it is still marked as receipt missing.", type="negative")
            else:
                ui.notify("Could not accept match: no matched receipt is available", type="negative")

        def _reject_match(lid: str):
            svc.reject_match(lid)
            _refresh_matches()
            ui.notify("Match rejected", type="warning")

        def _reconsider(lid: str):
            svc.reconsider_receipts(lid)
            _refresh_matches()
            ui.notify("Previous receipts can be suggested on the next match run.")

        def _update_filter_chips():
            counts = {
                "all": total, "review": n_review, "missing": n_missing, "unmatched": n_unmatched,
                "high": n_high, "approved": n_approved,
                "not_scanned": sum(q.transaction.match_status == "not_scanned" for q in queue),
            }
            for key, (label, button) in filter_buttons.items():
                button.set_text(f"{label} ({counts[key]})")
                if key == state["filter"]:
                    button.props("unelevated", remove="flat")
                else:
                    button.props("flat", remove="unelevated")

        def _select_item(lid: str, shift: bool = False, ctrl: bool = False):
            """Handle row click with optional multi-select modifiers."""
            if shift:
                lids = displayed_lids
                anchor = state["selection_anchor"]
                state["selected_lid"] = None
                if anchor in lids and lid in lids:
                    lo, hi = sorted((lids.index(anchor), lids.index(lid)))
                    state["selected_lids"].update(lids[lo : hi + 1])
                else:
                    state["selected_lids"].add(lid)
                    state["selection_anchor"] = lid
            elif ctrl:
                _toggle_item_checkbox(lid, lid not in state["selected_lids"])
                return
            else:
                state["selected_lid"] = lid
                state["selected_lids"] = {lid}
                state["selection_anchor"] = lid
            _sync_match_selection()

        def _toggle_item_checkbox(lid: str, checked: bool, *, shift: bool = False):
            if shift:
                _select_item(lid, shift=True)
                return
            state["selected_lid"] = None
            if checked:
                state["selected_lids"].add(lid)
                state["selection_anchor"] = lid
            else:
                state["selected_lids"].discard(lid)
            _sync_match_selection()

        def _clear_match_selection():
            state["selected_lids"].clear()
            _sync_match_selection()

        def _toggle_select_all(e):
            if e.value == _select_all_value():
                return
            if e.value:
                state["selected_lids"] = set(row_selection_controls)
                state["selected_lid"] = state["selection_anchor"] = None
                _sync_match_selection()
            else:
                _clear_match_selection()

        def _toggle_receipt_missing(lid: str, is_currently_missing: bool):
            if is_currently_missing:
                svc.unmark_receipt_missing(lid)
                ui.notify("Receipt missing flag removed", type="info")
            else:
                svc.mark_receipt_missing(lid)
                ui.notify("Marked as receipt missing", type="positive")
            _refresh_matches()

        async def _do_rescan_selected(displayed_default: ReceiptMode | None):
            sel = list(state["selected_lids"])
            if not sel:
                ui.notify("Select one or more items first", type="warning")
                return
            await _start_auto_match(report_id=report_filter_id, line_ids=sel, displayed_default=displayed_default)

        def _remove_from_report(line_ids: list[str]):
            if not line_ids:
                ui.notify("Select one or more items first", type="warning")
                return
            if report_filter_id in ("", "__uncategorized__"):
                ui.notify("Select a specific report first", type="warning")
                return
            selected_ids = set(line_ids)
            drafts = {q.transaction.line_id for q in queue if q.transaction.manual_draft}
            card_ids = [lid for lid in line_ids if lid not in drafts]
            if selected_ids & drafts:
                ui.notify("Change draft report assignments on the Cash or Mileage page.", type="info")
            if not card_ids:
                return
            svc.assign_transactions_to_report(card_ids, None)
            if report_select is not None:
                report_select.set_options(
                    _report_header_options(svc.get_expense_report_groups(), svc.get_transactions(include_manual=True))
                )
            ui.notify(f"Removed {len(card_ids)} item(s) from report", type="positive")
            _refresh_matches()

        def _do_bulk_approve_selected():
            sel = state["selected_lids"].copy()
            if not sel:
                ui.notify("Select one or more items first", type="warning")
                return
            displayed = {
                q.transaction.line_id: doc.source_file if doc else None
                for q in queue if q.transaction.line_id in sel
                and ((doc := q.display_receipt) or q.transaction.receipt_missing)
            }
            try:
                count = svc.approve_matches(list(displayed), displayed_receipts=displayed)
            except OSError as exc:
                ui.notify(f"Could not approve the selected items: {exc}", type="negative")
                return
            _refresh_matches()
            skipped = len(sel - {q.transaction.line_id for q in queue if q.transaction.approved})
            message = f"Approved {count} selected item{'s' if count != 1 else ''}"
            if skipped:
                prefix = f"{message}. " if count else ""
                transactions = "transaction" if skipped == 1 else "transactions"
                ui.notify(
                    f"{prefix}Skipped {skipped} selected {transactions}. Review the receipts for those rows.",
                    type="warning",
                )
            elif count:
                ui.notify(message, type="positive")
            else:
                ui.notify("All selected items are already approved", type="info")

        def _do_bulk_unapprove_selected():
            sel = list(state["selected_lids"])
            if not sel:
                ui.notify("Select one or more items first", type="warning")
                return
            count = svc.unapprove_matches(sel)
            if count:
                ui.notify(f"Unapproved {count} selected item{'s' if count != 1 else ''}", type="positive")
            else:
                ui.notify("No selected items were approved", type="info")
            _refresh_matches()

        def _do_bulk_reject_selected():
            sel = list(state["selected_lids"])
            if not sel:
                ui.notify("Select one or more items first", type="warning")
                return
            count = svc.reject_matches(sel)
            ui.notify(f"Rejected {count} selected match{'es' if count != 1 else ''}", type="warning")
            _refresh_matches()

        def _do_bulk_unmark_missing():
            sel = list(state["selected_lids"])
            if not sel:
                ui.notify("Select one or more items first", type="warning")
                return
            for lid in sel:
                svc.unmark_receipt_missing(lid)
            ui.notify(f"Removed receipt-missing flag from {len(sel)} selected item{'s' if len(sel) != 1 else ''}", type="positive")
            _refresh_matches()


        def _build_match_selection_toolbar() -> tuple[ui.element, ui.label]:
            toolbar, count_label, actions = _table_selection_toolbar("Matching selection", _clear_match_selection)
            action_specs = [
                ("Approve", "Approve selected", "check", _do_bulk_approve_selected, ""),
                ("Unapprove", "Unapprove selected", "undo", _do_bulk_unapprove_selected, ""),
                ("Rescan", "Rescan selected", "refresh", _do_rescan_selected, ""),
                ("Reject", "Reject selected", "close", _do_bulk_reject_selected, "selection-destructive"),
                ("Mark Missing", "Mark selected as receipt missing", "do_not_disturb", _do_bulk_mark_missing, ""),
                ("Undo Missing", "Undo receipt missing", "undo", _do_bulk_unmark_missing, ""),
            ]
            if report_filter_id not in ("", "__uncategorized__"):
                action_specs.append((
                    "Remove from report", "Remove selected from report", "remove_circle_outline",
                    lambda: _remove_from_report(list(state["selected_lids"])), "selection-destructive",
                ))
            with actions:
                for text, label, icon, callback, css in action_specs:
                    button = ui.button(text, icon=icon, color=None).props(
                        f'flat no-caps size=sm aria-label="{label}"'
                    ).classes(css)
                    if callback is _do_rescan_selected:
                        _bind_receipt_ai_action(button, "selected transactions", _do_rescan_selected)
                    else:
                        button.on_click(callback)
            return toolbar, count_label

        def _match_row_activity(item: MatchReviewItem) -> str:
            t = item.transaction
            return _row_activity_html(
                t.line_id, "Evaluating match",
                f'<span class="status-dot status-dot-{item.display_status}"></span>',
                waits_for_receipts=not (t.approved or t.receipt_missing),
            )

        def _update_amount_cells(lid: str) -> None:
            amount = display_amounts[lid]
            usd_cell, currency_cell = row_amount_cells[lid]
            if amount.usd is None:
                usd_text = "\u2026" if amount.status == "pending" else "\u2014"
            else:
                usd_text = format_usd(amount.usd)
                if amount.status in ("estimated", "mileage_estimate"):
                    usd_text = "\u2248" + usd_text
            usd_cell.set_text(usd_text)
            hint = {
                "estimated": "Estimated using an ECB reference rate; may differ from the amount billed.",
                "mileage_estimate": "Estimated at the IRS mileage rate; Oracle's reimbursement may differ.",
                "pending": "Loading historical exchange rates.",
                "unavailable": "USD amount unavailable.",
            }.get(amount.status)
            if hint:
                usd_cell.props["title"] = hint
            else:
                usd_cell.props(remove="title")

            currency_text = amount.currency or "\u2014"
            if amount.original:
                currency_text += f" ({amount.original})"
            currency_cell.set_text(currency_text)

        def _build_match_row(lid: str) -> tuple[ui.element, ui.checkbox]:
            row = ui.element("div").classes("match-grid").style(
                "padding-block:8px;border-bottom:1px solid var(--border-subtle);"
                "font-size:0.875rem;color:var(--text-secondary);"
                "cursor:pointer;transition:background 0.1s;user-select:none;"
            )
            row.on(
                "click",
                lambda e: _select_item(
                    lid,
                    shift=e.args.get("shiftKey", False) if isinstance(e.args, dict) else False,
                    ctrl=e.args.get("ctrlKey", False) or e.args.get("metaKey", False)
                    if isinstance(e.args, dict) else False,
                ),
                ["shiftKey", "ctrlKey", "metaKey"],
            )
            with row:
                checkbox = ui.checkbox("").props("dense size=xs").style("margin:0;padding:0;min-height:0")
                checkbox.on("click.stop")
                checkbox.on(
                    "update:model-value",
                    lambda e: _toggle_item_checkbox(lid, e.args[0], shift=e.args[1]),
                    js_handler="(checked, event) => emit(checked, Boolean(event?.shiftKey))",
                )
            return row, checkbox

        def _render_table(items: list[MatchReviewItem]):
            nonlocal displayed_lids
            filtered_count = len(items)
            table_count.set_text(
                (f"{filtered_count} of {total}" if filtered_count != total else str(total))
                + f" match{'es' if total != 1 else ''}"
            )
            table_count_bar.set_visibility(bool(items))
            table_header.set_visibility(bool(items))
            no_matches.set_visibility(not items)
            layout_container.classes(add="match-list" if items else None, remove="match-list" if not items else None)
            # Keep the header and horizontal scroll container mounted across data changes.
            sc, sa = state["sort_col"], state["sort_asc"]
            for col, (label, element) in sort_labels.items():
                element.set_text(f"{label}{_sort_arrow(sc, sa, col)}")
                element.classes(add="match-sort-active" if sc == col else None,
                                remove="match-sort-active" if sc != col else None)

            by_id = {item.transaction.line_id: item for item in items}
            order = list(by_id)

            for lid in row_slots.keys() - by_id.keys():
                row_slots.pop(lid).delete()
                row_items.pop(lid)
                row_activity.pop(lid)
                row_amount_cells.pop(lid)
                row_approval_icons.pop(lid, None)
                row_selection_controls.pop(lid)
            for lid in order:
                item = by_id[lid]
                previous = row_items.get(lid)
                row_items[lid] = item
                if previous is not None and _same_match_contents(previous, item):
                    if previous.transaction.approved != item.transaction.approved:
                        if icon := row_approval_icons.get(lid):
                            icon.set_visibility(item.transaction.approved)
                        row_activity[lid].set_content(_match_row_activity(item))
                    _update_amount_cells(lid)
                    continue
                if lid not in row_slots:
                    with rows_container, ui.element("div") as slot:
                        row_slots[lid] = slot
                        row_selection_controls[lid] = _build_match_row(lid)
                else:
                    row_approval_icons.pop(lid, None)
                row_el, row_checkbox = row_selection_controls[lid]
                for cell in tuple(row_el.default_slot.children):
                    if cell is not row_checkbox:
                        cell.delete()
                with row_slots[lid]:
                    t = item.transaction
                    status_colors = {
                        "high": "var(--color-high)", "medium": "var(--color-medium)",
                        "low": "var(--color-low)", "unmatched": "var(--color-unmatched)",
                    }
                    left_accent = f"box-shadow:inset 3px 0 0 {status_colors.get(item.display_status, 'var(--border-default)')};"
                    row_el.style(left_accent)
                    with row_el:
                        row_activity[lid] = ui.html(_match_row_activity(item))

                        with ui.element("div").props("data-ea-column=merchant").style(
                            "overflow:hidden;white-space:nowrap;text-overflow:ellipsis"
                        ):
                            merchant_lbl = ui.label(t.merchant).classes("font-semibold text-slate-800 text-sm")
                            if t.translated_merchant_name:
                                merchant_lbl.tooltip(t.translated_merchant_name)
                            if t.manual_draft:
                                ui.label(f"{t.manual_draft.kind.title()} draft").classes("text-xs text-slate-500")

                        ui.label(t.date).props("data-ea-column=date").classes("text-slate-500 text-sm")

                        usd_cell = ui.label().props("data-ea-column=amount").classes(
                            "text-right text-sm font-medium whitespace-nowrap"
                        ).style("font-variant-numeric:tabular-nums")
                        currency_cell = ui.label().props("data-ea-column=currency").classes(
                            "truncate text-sm text-slate-500"
                        )
                        row_amount_cells[lid] = usd_cell, currency_cell
                        _update_amount_cells(lid)

                        badge = ui.html(_review_badge_html(item)).props("data-ea-column=match")
                        if item.alternatives:
                            badge.tooltip("Suggested receipt. Use Choose receipt to link it.")

                        with ui.element("div").props("data-ea-column=type").style(
                            "overflow:hidden;white-space:nowrap;text-overflow:ellipsis;"
                            "color:var(--text-muted);font-size:0.75rem"
                        ):
                            category_label = ui.label(t.expense_type or "\u2014").classes(
                                "text-slate-500" if t.expense_type else "text-slate-300"
                            )

                            if t.category_reason:
                                category_label.tooltip(t.category_reason)

                        saved_description = t.manual_draft.description if t.manual_draft else t.rich_description
                        description = ui.label(saved_description or "\u2014").classes(
                            "min-w-0 truncate px-1.5 text-xs"
                        ).classes("text-slate-500" if saved_description else "text-slate-300").props(
                            "data-ea-column=description"
                        )
                        if t.manual_draft and t.rich_description != saved_description:
                            description.tooltip(f"Suggested description: {t.rich_description}")
                        elif saved_description:
                            description.tooltip(saved_description)

                        with ui.element("div").classes("match-receipt-cell").props("data-ea-column=receipt"):
                            if doc := item.display_receipt:
                                _receipt_thumbnail(doc)
                                with ui.row().classes("items-center flex-nowrap gap-1 min-w-0 text-xs text-slate-500"):
                                    if item.receipt:
                                        with ui.element("span").classes("inline-flex shrink-0").props(
                                            'role=img aria-label="Approved receipt match"'
                                        ).tooltip("Approved receipt match") as approved_icon:
                                            ui.icon("verified", color="positive")
                                        approved_icon.set_visibility(t.approved)
                                        row_approval_icons[t.line_id] = approved_icon
                                    _scanned_text(doc.vendor or doc.filename, doc.vendor_english, "truncate")
                            else:
                                ui.label("\u2014").classes("text-slate-300")
                                if t.receipt_missing:
                                    with ui.element("span").classes("inline-flex shrink-0").props(
                                        'role=img aria-label="Approved without receipt"'
                                    ).tooltip("Approved without receipt") as approved_icon:
                                        ui.icon("verified", color="positive")
                                    approved_icon.set_visibility(t.approved)
                                    row_approval_icons[t.line_id] = approved_icon

                        with ui.element("div").props("data-ea-column=missing").style("text-align:center"):
                            if t.receipt_missing:
                                ui.icon("do_not_disturb").style(
                                    "font-size:1rem;color:#d97706"
                                ).tooltip("Receipt marked missing")

            if order != displayed_lids:
                for index, lid in enumerate(order):
                    slot = row_slots[lid]
                    if rows_container.default_slot.children[index] is not slot:
                        slot.move(target_index=index)
                displayed_lids = order

        def _do_bulk_mark_missing():
            for lid in list(state["selected_lids"]):
                svc.mark_receipt_missing(lid)
            ui.notify(f"Marked {len(state['selected_lids'])} item(s) as receipt missing", type="positive")
            _refresh_matches()

        def _render_detail(item: MatchReviewItem) -> Callable[[bool], None] | None:
            update_approval = None
            t = item.transaction
            manual = t.manual_draft
            status_color = {
                "high": "#16a34a", "medium": "#d97706", "low": "#dc2626", "unmatched": "#6b7280"
            }.get(item.display_status, "#6b7280")

            with ui.element("div").classes("detail-panel"):
                ui.element("div").style(f"height:4px;background:{status_color};width:100%")

                # Transaction header
                with ui.element("div").classes("detail-panel-header"):
                    ui.label(t.merchant).classes("text-lg font-bold text-slate-800")
                    if t.translated_merchant_name:
                        ui.label(t.translated_merchant_name).classes("text-sm text-slate-500 -mt-1 italic")
                    with ui.row().classes("items-center gap-3 mt-1"):
                        if manual:
                            ui.label(f"{t.currency} {t.amount}").classes("text-xl font-bold text-slate-900")
                            if manual.kind == "mileage":
                                ui.label(f"{manual.miles} miles · IRS estimate").classes("text-sm text-slate-500")
                        else:
                            ui.label(f"${t.amount}").classes("text-xl font-bold text-slate-900")
                            if t.currency and t.currency != "USD":
                                ui.label(f"({t.currency} {t.amount})").classes("text-sm text-slate-500")
                        ui.label(t.date).classes("text-sm text-slate-500")
                    with ui.row().classes("items-center gap-2 mt-3"):
                        ui.html(_review_badge_html(item))
                        approval_status = ui.label("Suggested receipt · Not linked" if item.alternatives else "").classes(
                            "text-xs font-semibold text-slate-500"
                        ).props(
                            'role=status aria-live=polite'
                        )
                with ui.element("div").classes("detail-panel-body"):
                    draft = detail_drafts.setdefault(t.line_id, {})

                    def _save_details():
                        if not draft:
                            return
                        try:
                            svc.update_transaction_details(t.line_id, **draft)
                        except (OSError, ValueError) as exc:
                            ui.notify(str(exc), type="negative")
                            return
                        detail_drafts.pop(t.line_id, None)
                        ui.notify("Expense details saved", type="positive")
                        _refresh_matches()

                    def _edit_detail(field: str, value: str, original: str):
                        if value == original:
                            draft.pop(field, None)
                        else:
                            draft[field] = value
                        save_details.set_enabled(bool(draft))

                    with ui.column().classes("w-full gap-2 mb-4"):
                        original_description = manual.description if manual else t.rich_description
                        if manual:
                            report = t.report_name or ("Unavailable report" if manual.report_id else "Unassigned")
                            ui.label(f"{manual.kind.title()} draft · {report}").classes("text-xs text-slate-500")
                            draft_url = f"/{manual.kind}"
                            if t.report_id:
                                draft_url += "?" + urllib.parse.urlencode({"report": t.report_id})
                            ui.link(f"Edit {manual.kind} draft details", draft_url).classes("text-xs")
                            ui.label(f"Expense type: {t.expense_type}").classes("text-sm")
                        else:
                            options = svc.get_portal_expense_types()
                            expense_type = draft.get("expense_type", t.expense_type)
                            type_select = ui.select(
                                options, label="Expense type", value=expense_type if expense_type in options else None,
                                with_input=True,
                            ).props("outlined dense").classes("w-full")
                            if not options:
                                type_select.disable()
                                ui.link("Add your Oracle expense types in Settings", "/settings").classes("text-xs")
                            type_select.on_value_change(lambda e: _edit_detail("expense_type", e.value or "", t.expense_type))
                            if t.category_reason:
                                ui.label(t.category_reason).classes("text-xs text-slate-500")
                        description = ui.input(
                            "Description", value=draft.get("description", original_description),
                        ).props(f"outlined dense maxlength={MAX_DESCRIPTION_LENGTH}").classes("w-full")
                        if manual and t.rich_description != original_description:
                            ui.label(f"Suggested description: {t.rich_description}").classes("text-xs text-slate-500")

                        async def _generate_description(displayed_default: ReceiptMode | None):
                            ai = await _confirm_receipt_ai(
                                "generate a description for this transaction", use="description",
                                details="Review the draft and choose Save details to keep it.",
                                displayed_default=displayed_default,
                            )
                            if not ai or description.is_deleted:
                                return
                            original = description.value
                            generated = ""

                            def work(on_status):
                                nonlocal generated
                                on_status(f"Receipt AI provider: {_RECEIPT_AI_LABELS[ai.mode]}")
                                generated = svc.generate_match_description(
                                    t.line_id, t.matched_receipt, ai, cancel_check=activity_log.is_cancel_requested,
                                    on_warning=lambda message: activity_log.emit("warning", message),
                                )
                                # Keep purchase text out of the background task log.
                                return {"draft_ready": True}

                            def show_draft(_):
                                if description.is_deleted or description.value != original:
                                    ui.notify("Selection or description changed. No draft applied.", type="info")
                                    return
                                description.set_value(generated)
                                _edit_detail("description", generated, original_description)
                                description.run_method("focus")

                            _run_background(
                                "Generate description", work, "", on_done=show_draft,
                                target=_activity_target("/matching", report_filter_id, line=t.line_id),
                                cancel_event=threading.Event() if ai.mode == "local" else None,
                            )

                        with ui.row().classes("w-full items-center justify-end gap-2"):
                            if manual and t.rich_description != original_description:
                                ui.button("Use suggestion", on_click=lambda: description.set_value(t.rich_description)).props(
                                    "flat no-caps size=sm",
                                )
                            if item.receipt:
                                generate = ui.button("Generate description", icon="auto_awesome").props(
                                    "no-caps outline size=sm",
                                ).classes("action-btn")
                                _bind_receipt_ai_action(generate, "description", _generate_description)
                            save_details = ui.button("Save details", on_click=_save_details).props(
                                "no-caps outline size=sm",
                            ).classes("action-btn").set_enabled(bool(draft))
                        description.on_value_change(
                            lambda e: _edit_detail("description", e.value or "", original_description),
                        )

                    # Receipt preview
                    if item.receipt:
                        r = item.receipt
                        if len(r.matched_line_ids) > 1:
                            ui.label(
                                f"This receipt is linked to {len(r.matched_line_ids)} transactions. "
                                "Check that each has a separate payment."
                            ).classes("text-xs text-amber-700 mb-2")
                            for other in queue:
                                row = other.transaction
                                if row.line_id != t.line_id and row.line_id in r.matched_line_ids:
                                    ui.label(" · ".join(filter(None, (
                                        row.merchant, row.amount, row.currency, row.date,
                                    )))).classes("text-xs text-slate-500 mb-2")
                        with ui.row().classes("items-center gap-2 mb-3"):
                            ui.icon("description").classes("text-sm text-slate-400")
                            _scanned_text(r.vendor or r.filename, r.vendor_english, "text-sm font-semibold text-slate-700")
                            ui.html(_receipt_scan_status_html(r.analyzed, path=r.source_file))
                        if r.total:
                            with ui.row().classes("items-center gap-2 mb-2"):
                                ui.label(f"Receipt: {r.display_total}").classes("text-xs text-slate-500")
                                if r.date:
                                    ui.label(f"· {r.date}").classes("text-xs text-slate-400")

                        _render_match_preview(r)
                    else:
                        if t.receipt_missing:
                            with ui.element("div").style(
                                "height:100px;background:#fffbeb;border-radius:8px;"
                                "border:2px dashed #fde68a;display:flex;flex-direction:column;"
                                "align-items:center;justify-content:center;gap:6px;"
                            ):
                                ui.icon("do_not_disturb").classes("text-2xl text-amber-400")
                                ui.label("Receipt Missing").classes("text-xs text-amber-600 font-medium")
                        elif t.receipt_unavailable:
                            with ui.column().classes("gap-1 rounded-lg p-3 w-full").style(
                                "background:var(--bg-surface);border:1px solid var(--border-default)"
                            ):
                                with ui.row().classes("items-center gap-2 text-sm font-semibold"):
                                    ui.icon("error", color="negative").props("aria-hidden=true")
                                    ui.label("Previously matched receipt is unavailable")
                                ui.link("Review unavailable receipts", _UNAVAILABLE_RECEIPTS_URL).classes("text-sm")
                        elif item.alternatives:
                            ui.label("Suggested receipts").classes("text-sm font-semibold")
                            ui.label("Compare the originals, then use Choose receipt to link one.").classes(
                                "text-xs text-slate-500 mb-2"
                            )
                            for index, suggested in enumerate(item.alternatives):
                                with ui.element("div").classes("w-full rounded-lg border p-3 mb-2"):
                                    with ui.row().classes("items-center w-full gap-2"):
                                        score = t.suggestion_scores.get(suggested.source_file)
                                        if score is not None:
                                            ui.html(_suggestion_badge_html(score))
                                        ui.html(_receipt_scan_status_html(suggested.analyzed, path=suggested.source_file))
                                    _scanned_text(suggested.vendor or suggested.filename, suggested.vendor_english,
                                                  "text-sm font-semibold")
                                    ui.label(" · ".join(filter(None, (suggested.display_total, suggested.date)))).classes(
                                        "text-xs text-slate-500"
                                    )
                                    if hint := t.suggestion_reasons.get(suggested.source_file):
                                        ui.label(hint).classes("text-xs mt-1")
                                    _render_match_preview(suggested, lazy=index > 0)
                        else:
                            with ui.element("div").style(
                                "height:100px;background:#fef2f2;border-radius:8px;"
                                "border:2px dashed #fca5a5;display:flex;flex-direction:column;"
                                "align-items:center;justify-content:center;gap:6px;"
                            ):
                                ui.icon("image_not_supported").classes("text-2xl text-red-300")
                                ui.label(
                                    "Not scanned for a receipt" if t.match_status == "not_scanned" else "No receipt matched",
                                ).classes("text-xs text-red-400 font-medium")

                    # Reasoning
                    if t.match_reason:
                        with ui.element("div").style(
                            "margin-top:16px;padding:12px;background:var(--bg-surface);"
                            "border-radius:8px;border:1px solid var(--border-subtle);"
                        ):
                            ui.label("Reasoning").classes("text-xs font-semibold text-slate-400 tracking-wider mb-1")
                            ui.label(t.match_reason).classes("text-xs text-slate-600 leading-relaxed")

                # Action buttons
                with ui.element("div").classes("detail-panel-actions"):
                    lid = t.line_id

                    def _manual_pick():
                        nonlocal receipt_picker
                        if receipt_picker is not None and receipt_picker.value:
                            return

                        with page:
                            receipt_picker = _open_manual_pick_dialog(
                                lid, svc.get_receipts(), _refresh_matches,
                                alternatives=item.alternatives, scores=t.suggestion_scores, reasons=t.suggestion_reasons,
                            )

                    async def _rescan_single(displayed_default: ReceiptMode | None):
                        await _start_auto_match(
                            report_id=report_filter_id, line_ids=[lid], displayed_default=displayed_default,
                        )

                    with ui.row().classes("items-center gap-2 flex-wrap"):
                        if item.receipt or t.receipt_missing:
                            accept_btn = ui.button(
                                "Accept", icon="check", on_click=lambda: _accept_match(item),
                            ).props(
                                "color=positive no-caps outline size=sm"
                            ).classes("action-btn")
                            if item.receipt:
                                ui.button(
                                    "Reject", icon="close", on_click=lambda: _reject_match(lid),
                                ).props(
                                    "color=negative no-caps outline size=sm"
                                ).classes("action-btn")

                            def _update_approval(approved: bool):
                                accept_btn.set_text("Accepted" if approved else "Accept")
                                accept_btn.props(remove="outline unelevated")
                                accept_btn.props("unelevated" if approved else "outline")
                                accept_btn.props(f'aria-pressed={str(approved).lower()}')
                                accept_btn.set_enabled(not approved)
                                approval_status.set_text("Accepted" if approved else "Not yet accepted")
                                approval_status.style(
                                    "color:var(--q-positive)" if approved else "color:var(--text-muted)"
                                )

                            _update_approval(t.approved)
                            update_approval = _update_approval
                        elif t.match_reason == "Rejected by user.":
                            approval_status.set_text("Rejected")
                            approval_status.style("color:var(--q-negative)")
                            ui.button("Rejected", icon="close").props(
                                'color=negative no-caps unelevated size=sm aria-pressed=true'
                            ).classes("action-btn").disable()

                        if t.has_rejections:
                            ui.button(
                                "Undo rejections", icon="undo", on_click=lambda _, lid=lid: _reconsider(lid),
                            ).props("no-caps outline size=sm").classes("action-btn")

                        if not item.receipt and not t.receipt_missing:
                            ui.button(
                                "Receipt Missing",
                                icon="do_not_disturb",
                                on_click=lambda _, lid=lid: _toggle_receipt_missing(lid, False),
                            ).props("no-caps outline size=sm color=amber").classes("action-btn")
                        elif t.receipt_missing:
                            ui.button(
                                "Undo Receipt Missing",
                                icon="undo",
                                on_click=lambda _, lid=lid: _toggle_receipt_missing(lid, True),
                            ).props("no-caps outline size=sm").classes("action-btn")

                        ui.button("Choose receipt", icon="image_search", on_click=_manual_pick).props(
                            "no-caps outline size=sm"
                        ).classes("action-btn")

                        rescan = ui.button("Rescan", icon="refresh").props(
                            "no-caps outline size=sm"
                        ).classes("action-btn")
                        _bind_receipt_ai_action(rescan, "this transaction", _rescan_single)

                        if not manual and report_filter_id not in ("", "__uncategorized__"):
                            ui.button("Remove from report", icon="remove_circle_outline",
                                      on_click=lambda: _remove_from_report([lid])).props(
                                "no-caps outline size=sm color=negative"
                            ).classes("action-btn")
            return update_approval

        with column_layout:
            selection_toolbar, selection_count = _build_match_selection_toolbar()
            sort_labels: dict[str, tuple[str, ui.label]] = {}
            with ui.element("div").classes("data-table-scroll match-list").props(
                'tabindex=0 role=region aria-label="Matches table"'
            ) as layout_container:
                with ui.row().classes("match-list-toolbar items-center gap-x-3 gap-y-2 px-3 py-3") as table_count_bar:
                    table_count = ui.label().classes("text-sm font-semibold text-slate-600")
                with ui.element("div").classes("match-grid ea-column-head").style(
                    "padding-block:8px;font-size:0.7rem;font-weight:700;text-transform:uppercase;"
                    "letter-spacing:0.06em;color:var(--text-muted);"
                    "background:var(--bg-surface);border-bottom:2px solid var(--border-default);border-radius:8px 8px 0 0;"
                    "position:sticky;top:0;z-index:10;"
                ) as table_header:
                    select_all = ui.checkbox(on_change=_toggle_select_all).props(
                        'dense size=xs aria-label="Select all matches"'
                    ).style("margin:0;padding:0;min-height:0")
                    ui.element("div")  # status dot column
                    for col, label, *_ in _MATCH_COLUMNS[2:-1]:
                        element = ui.label(label).classes("sortable-header").props(f"data-ea-column={col}").style(
                            "cursor:pointer;padding:4px 6px;border-radius:4px;transition:all 0.15s;user-select:none;"
                        ).on("click", lambda _, c=col: _match_toggle_sort(c))
                        sort_labels[col] = label, element
                    with ui.element("div").props("data-ea-column=missing").classes("flex items-center"):
                        ui.icon("do_not_disturb").style("font-size:0.85rem;color:#94a3b8").tooltip("Receipt Missing")
                with ui.element("div") as no_matches:
                    _empty_state("filter_list", "No items match this filter", "Try a different filter.")
                rows_container = ui.element("div")
        _render_all(reorder=True)
        ui.run_javascript(_RECEIPT_LIST_PREVIEWS_JS.replace("__LIST_ID__", str(layout_container.id)))
        ui.run_javascript(
            _MATCH_VIEWPORT_JS.replace("__TABLE_ID__", str(layout_container.id))
            .replace("__ROWS_ID__", str(rows_container.id))
            .replace("__DETAIL_ID__", str(match_detail_slot.id))
            .replace("__TOOLBAR_ID__", str(selection_toolbar.id))
        )
        ui.timer(1.0, _refresh_matches)

        # Keyboard shortcuts
        def _on_key(e):
            if not e.action.keydown or (receipt_picker is not None and receipt_picker.value):
                return
            key = e.key.name
            selected_lid = state.get("selected_lid")
            if not selected_lid:
                return
            item = None
            for q in queue:
                if q.transaction.line_id == selected_lid:
                    item = q
                    break
            if not item:
                return

            if key == "a" and (item.receipt or item.transaction.receipt_missing):
                if not item.transaction.approved:
                    _accept_match(item)
            elif key == "r" and item.receipt:
                _reject_match(item.transaction.line_id)
            elif e.key.arrow_down or key == "j" or e.key.arrow_up or key == "k":
                offset = 1 if e.key.arrow_down or key == "j" else -1
                index = displayed_lids.index(selected_lid) + offset
                if 0 <= index < len(displayed_lids):
                    _select_item(displayed_lids[index])

        ui.keyboard(on_key=_on_key)


def _open_manual_pick_dialog(
    line_id: str, receipts: list[ReceiptDoc], on_done: Callable[[], None], *,
    alternatives: list[ReceiptDoc] | None = None,
    scores: dict[str, int] | None = None, reasons: dict[str, str] | None = None,
) -> ui.dialog:
    eligible = {r.source_file: r for r in receipts if r.scannable}
    suggested = {r.source_file: eligible[r.source_file] for r in alternatives or () if r.source_file in eligible}
    ordered = (suggested | eligible).values()
    scores = scores or {}
    reasons = reasons or {}
    receipt_scans = activity_log.get_receipt_scans()

    async def _assign_receipt(receipt_path: str) -> None:
        try:
            try:
                svc.set_manual_match(line_id, receipt_path)
            except ReceiptAlreadyLinked as exc:
                with ui.dialog() as confirm, ui.card().classes("max-w-md gap-3 p-5"):
                    ui.label("This receipt is already in use").classes("text-lg font-bold")
                    ui.label(f"{exc} Only share it if it documents separate payments.")
                    with ui.row().classes("w-full justify-end"):
                        ui.button("Cancel", on_click=confirm.close).props("flat no-caps autofocus")
                        ui.button("Link separate payment", on_click=lambda: confirm.submit(True)).props("no-caps")
                try:
                    if not await confirm:
                        return
                finally:
                    confirm.delete()
                svc.set_manual_match(line_id, receipt_path, allow_shared=True)
        except ValueError as exc:
            ui.notify(str(exc), type="negative")
            return
        ui.notify("Receipt assigned", type="positive")
        dlg.close()
        on_done()

    def _on_search(e: events.ValueChangeEventArguments) -> None:
        query = (e.value or "").strip().lower()
        has_matches = False
        for r, row in receipt_rows:
            matches = not query or _receipt_matches_search(r, query, receipt_scans.get(r.source_file))
            row.set_visibility(matches)
            has_matches = has_matches or matches
        heading.set_visibility(has_matches)
        rows.set_visibility(has_matches)
        empty_results.set_visibility(not has_matches)
        ui.run_javascript(f"{{ const list = getHtmlElement({scroll.id}); if (list) list.scrollTop = 0; }}")

    def _render_choice(r: ReceiptDoc) -> ui.element:
        async def _choose() -> None:
            await _assign_receipt(r.source_file)

        with ui.element("div").classes("receipt-grid receipt-card").on(
            "click", _choose, args=[], js_handler=_SCANNED_TEXT_CLICK if r.vendor_english else None,
        ) as row:
            _receipt_thumbnail(r)
            ui.html(_receipt_cells_html(r, receipt_scans.get(r.source_file))).classes("receipt-cells")
            with ui.column().classes("gap-0 px-2 py-1"):
                if any(other != line_id for other in r.matched_line_ids):
                    ui.label("Linked to another transaction").classes("text-xs text-amber-700")
                if r.source_file in suggested:
                    ui.label("Suggested").classes("text-xs font-semibold").style("color:var(--badge-medium-color)")
                    if (score := scores.get(r.source_file)) is not None:
                        ui.html(_suggestion_badge_html(score))
                    if hint := reasons.get(r.source_file):
                        ui.label(hint).classes("text-xs text-slate-500 break-words max-w-full")
                ui.button("Assign").props("flat dense no-caps size=sm").on("click.stop", _choose, args=[])
        return row

    with ui.dialog().props('maximized aria-label="Select a Receipt"') as dlg, ui.card().classes("w-full h-full").style(
        "padding:0;gap:0;flex-wrap:nowrap;overflow:hidden"
    ):
        with ui.column().classes("w-full shrink-0 gap-2 px-4 py-3"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("Select a Receipt").classes("text-lg font-semibold text-slate-800")
                ui.button(icon="close", on_click=dlg.close).props('flat round dense aria-label="Close receipt picker"')
            ui.input(placeholder="Search receipts…", on_change=_on_search).props(
                'dense outlined clearable debounce=120 autofocus aria-label="Search receipts"'
            ).classes("w-full max-w-lg")
            if suggested:
                ui.label("Suggested receipts are shown first. Nothing is attached until you choose a receipt.").classes(
                    "text-sm text-slate-600"
                )

        with ui.element("div").classes("receipt-picker-scroll w-full px-4 pb-4").style(
            column_grid_style(_RECEIPT_PICKER_COLUMNS, 3)
        ).props('tabindex=0 role=region aria-label="Available receipts"') as scroll:
            with ui.element("div").classes("receipt-grid receipt-list-header") as heading:
                for column in _RECEIPT_PICKER_COLUMNS:
                    ui.label(column.label).classes(f"receipt-{column.key} px-2")
            with ui.element("div").classes("receipt-list-rows") as rows:
                receipt_rows = [(r, _render_choice(r)) for r in ordered]
            with ui.element("div") as empty_results:
                if receipt_rows:
                    _empty_state(
                        "search_off", "No receipts match your search", "Try a different vendor, filename, date, or amount.",
                    )
                else:
                    with ui.column().classes("w-full items-center gap-2 py-10"):
                        ui.label("No available receipts to assign.").classes("text-sm text-slate-500")
                        ui.link("Open Documents", "/documents").classes("text-sm")
            heading.set_visibility(bool(receipt_rows))
            rows.set_visibility(bool(receipt_rows))
            empty_results.set_visibility(not receipt_rows)

    previews_js = _RECEIPT_LIST_PREVIEWS_JS.replace("__LIST_ID__", str(rows.id))
    dlg.on("show", js_handler=f"() => {{ {previews_js} }}")
    dlg.on("before-hide", js_handler=f"() => getHtmlElement({rows.id})?.stopReceiptPreviews?.()")
    dlg.on("hide", dlg.delete, args=[])
    dlg.open()
    return dlg


@ui.page("/classification")
def page_classification():
    ui.navigate.to("/matching")


# ---------------------------------------------------------------------------
# Submit
# ---------------------------------------------------------------------------

def _submit_mini_stat(label: str, current: int, total: int, color: str):
    pct = int((current / total) * 100) if total else 0
    with ui.element("div").style("flex:1;min-width:120px"):
        ui.html(
            f'<div style="font-size:0.65rem;font-weight:600;color:var(--text-muted);'
            f'text-transform:uppercase;letter-spacing:0.05em;margin-bottom:2px">{label}</div>'
            f'<div style="font-size:1rem;font-weight:700;color:{color}">{current}/{total}</div>'
            f'<div class="review-progress" style="margin-top:4px;height:4px">'
            f'<div class="review-progress-fill" style="width:{pct}%;background:{color}"></div>'
            f"</div>"
        )


@ui.page("/history")
def page_history(request: Request):
    page_frame("History")
    try:
        svc.preserve_pending_history()
    except (ValueError, OSError) as exc:
        ui.label(f"Could not recover report history: {exc}").classes("text-red-600")
        return
    history_screen(
        svc.history, (request.query_params.get("submission") or "").strip(),
        _open_receipt_viewer,
    )


@ui.page("/cash")
def page_cash(request: Request):
    report_id = (request.query_params.get("report") or "").strip()
    page_frame("Cash", report_id)
    manual_expense_screen("cash", report_id, svc, manual_expenses)


@ui.page("/mileage")
def page_mileage(request: Request):
    report_id = (request.query_params.get("report") or "").strip()
    page_frame("Mileage", report_id)
    manual_expense_screen("mileage", report_id, svc, manual_expenses)


@ui.page("/submit")
def page_submit(request: Request):
    svc.purge_expired()

    selected_report_id = (request.query_params.get("report") or "").strip()
    named_report = selected_report_id not in ("", UNCATEGORIZED_REPORT_ID)
    report = None
    if named_report:
        report = next((g for g in svc.get_expense_report_groups() if g.id == selected_report_id), None)
    report_name = report.name if report else (
        "Uncategorized" if selected_report_id == UNCATEGORIZED_REPORT_ID else "All Transactions"
    )

    page_frame("Submit", selected_report_id)

    with ui.element("div").classes("page-container").style("max-width:860px"):

        ui.html('<div class="section-title">Submit</div>')
        ui.label("Prepare transactions in Oracle. You do not need to create a local report.").classes("section-subtitle")

        if named_report and report is None:
            _empty_state("send", "Report not found", "This local report may have been deleted or marked as submitted.")
            ui.link("Show All Transactions", "/submit").classes("block text-center mt-4")
            return

        r = svc.get_report_readiness(selected_report_id)
        created = report.created_at[:10] if report else ""
        pending_sub = svc.get_pending_submission(selected_report_id)
        manual_drafts = report_manual_drafts(svc, selected_report_id)
        has_manual_drafts = bool(manual_drafts)
        if report is None and not r.total_lines and not has_manual_drafts and not pending_sub:
            if selected_report_id == UNCATEGORIZED_REPORT_ID:
                _empty_state("send", "No uncategorized expenses", "Choose All (no filter) to see assigned expenses.")
            else:
                _empty_state("send", "No expenses to submit", "Import card charges or add a draft in Cash or Mileage.")
            return

        if named_report and (confirmed_number := svc.confirmed_oracle_report_number(selected_report_id)):
            ui.label(
                f"Oracle confirmed that {confirmed_number} was submitted. "
                "Choose Mark Report as Submitted to save it in app History."
            ).classes("text-sm font-semibold text-emerald-700 mb-4")

        # ---- Incomplete submission banner ----
        if pending_sub:
            with ui.element("div").classes("w-full mb-4").style(
                "background:#fff7ed;border:1px solid #fed7aa;border-radius:10px;"
                "padding:14px 18px"
            ):
                with ui.row().classes("items-center gap-3"):
                    ui.icon("replay").classes("text-amber-600").style(
                        "font-size:22px"
                    )
                    with ui.column().classes("gap-1"):
                        ui.label(
                            "Previous submission did not complete"
                        ).classes("text-sm font-semibold text-amber-900")
                        ui.label(
                            "Click Resume Submission to continue. If the browser window was closed, "
                            "the app will look for the draft on Oracle Expenses Home."
                            if r.total_lines or has_manual_drafts else
                            "This selection no longer contains any expenses. Discard the incomplete submission."
                        ).classes("text-xs text-amber-700")

        with ui.card().classes("w-full mb-5").style(
            "border-radius:14px;padding:24px 28px"
        ):
            # ---- Header row: icon + name + status badge ----
            with ui.row().classes("items-center justify-between w-full"):
                with ui.row().classes("items-center gap-4 flex-grow"):
                    if r.submission_status == "Submitted":
                        ui.icon("check_circle").classes("text-2xl text-green-600")
                    elif pending_sub:
                        ui.icon("replay").classes("text-2xl text-amber-500")
                    elif r.ready and r.total_lines > 0:
                        ui.icon("send").classes("text-2xl text-blue-600")
                    elif r.total_lines == 0:
                        ui.icon("folder_open").classes("text-2xl text-slate-400")
                    else:
                        ui.icon("error_outline").classes("text-2xl text-amber-500")

                    with ui.column().classes("gap-0"):
                        ui.label(report_name).classes("font-semibold text-slate-800 text-base")
                        with ui.row().classes("items-center gap-3"):
                            ui.label(f"{r.total_lines} line{'s' if r.total_lines != 1 else ''}").classes(
                                "text-xs text-slate-500"
                            )
                            if created:
                                ui.label(f"Created {created}").classes("text-xs text-slate-400")

                with ui.row().classes("items-center gap-2"):
                    if r.submission_status == "Submitted":
                        ui.html(
                            '<span style="display:inline-flex;align-items:center;gap:4px;'
                            'background:#dcfce7;color:#166534;padding:4px 12px;border-radius:999px;'
                            'font-size:0.75rem;font-weight:600">'
                            '<span class="material-icons" style="font-size:14px">check_circle</span>'
                            "Submitted</span>"
                        )
                    elif pending_sub:
                        ui.html(
                            '<span style="display:inline-flex;align-items:center;gap:4px;'
                            'background:#fff7ed;color:#9a3412;padding:4px 12px;border-radius:999px;'
                            'font-size:0.75rem;font-weight:600">'
                            '<span class="material-icons" style="font-size:14px">replay</span>'
                            "Incomplete</span>"
                        )
                    elif r.submission_status == "Partial":
                        ui.html(
                            '<span style="display:inline-flex;align-items:center;gap:4px;'
                            'background:#fef3c7;color:#92400e;padding:4px 12px;border-radius:999px;'
                            'font-size:0.75rem;font-weight:600">'
                            '<span class="material-icons" style="font-size:14px">pending</span>'
                            "Partial</span>"
                        )

            # ---- Review summary stats (mini progress bars) ----
            if r.total_lines > 0:
                with ui.row().classes("gap-4 w-full flex-wrap mt-4"):
                    _submit_mini_stat(
                        "Matched", r.matched, r.total_lines,
                        "#16a34a" if r.matched == r.total_lines else "#d97706",
                    )
                    _submit_mini_stat(
                        "Approved", r.approved, r.total_lines,
                        "#16a34a" if r.approved == r.total_lines else "#d97706",
                    )
                    _submit_mini_stat(
                        "Classified", r.classified, r.total_lines,
                        "#16a34a" if r.classified == r.total_lines else "#64748b",
                    )

            # ---- Ready: show detail breakdown ----
            if r.total_lines > 0 and r.ready:
                detail_parts: list[str] = []
                if r.with_receipt:
                    detail_parts.append(f"{r.with_receipt} with receipt")
                if r.receipt_missing_marked:
                    detail_parts.append(f"{r.receipt_missing_marked} marked receipt missing")
                if detail_parts:
                    with ui.element("div").classes("w-full mt-3"):
                        ui.label(" · ".join(detail_parts)).classes("text-xs text-slate-500")

            # ---- Not ready: warning + attention items table ----
            if r.total_lines > 0 and not r.ready:
                with ui.element("div").classes("w-full mt-3").style(
                    "background:#fffbeb;border:1px solid #fde68a;border-radius:8px;padding:12px 16px"
                ):
                    with ui.row().classes("items-center gap-2 mb-1"):
                        ui.icon("warning").classes("text-amber-500").style("font-size:18px")
                        ui.label("Partial Submission" if r.submittable else "Review required").classes(
                            "text-sm font-semibold text-amber-800"
                        )
                    if r.submittable:
                        ui.label(
                            f"{r.submittable_lines}/{r.total_lines} transaction"
                            f"{'s are' if r.total_lines != 1 else ' is'} ready to submit. "
                            f"{r.needs_fix} item{'s' if r.needs_fix != 1 else ''} listed below will be left out."
                        ).classes("text-xs text-amber-700")
                    elif r.pending_payment_line_ids:
                        ui.label("Select a row to review its payment in Matching.").classes("text-xs text-amber-700")
                    elif r.needs_fix:
                        ui.label(
                            "Select a row below to check its receipt or mark it missing in Matching."
                        ).classes("text-xs text-amber-700")
                    if r.missing_justification:
                        ui.label(
                            "Select the transactions without an expense type to choose a category in Matching."
                        ).classes("text-xs text-amber-700")

                if r.attention_items:
                    ui.label("Items Needing Attention").classes(
                        "text-sm font-semibold text-slate-700 mt-4 mb-2"
                    )
                    attention_columns = (
                        Column("merchant", "Merchant"), Column("date", "Date"),
                        Column("amount", "Amount"), Column("issue", "Issue"),
                    )
                    with (
                        table_columns("submit-attention", "Items needing attention", attention_columns),
                        ui.element("div").classes("data-table-scroll"),
                        ui.element("table").classes("data-table"),
                    ):
                        with ui.element("thead"):
                            with ui.element("tr"):
                                for col in attention_columns:
                                    with ui.element("th"):
                                        ui.label(col.label)
                        with ui.element("tbody"):
                            for item in r.attention_items:
                                _curr = item.currency if item.currency and item.currency != "USD" else ""
                                needs_review = (
                                    item.line_id in r.missing_justification_line_ids
                                    or item.line_id in r.pending_payment_line_ids
                                )
                                review_url = _activity_target(
                                    "/matching", selected_report_id, line=item.line_id,
                                    filter="" if needs_review else "missing",
                                )
                                row = ui.element("tr").style("cursor:pointer")
                                row.on("click", lambda _, url=review_url: ui.navigate.to(url))
                                with row:
                                    with ui.element("td"):
                                        ui.label(item.merchant).classes("font-semibold")
                                    with ui.element("td"):
                                        ui.label(item.date)
                                    with ui.element("td"):
                                        with ui.row().classes("items-center gap-1"):
                                            ui.label(item.amount)
                                            if _curr:
                                                ui.label(_curr).classes("text-xs text-slate-400")
                                    with ui.element("td"):
                                        ui.label(item.issue).classes("font-medium text-red-600")

            cash_option = mileage_option = None
            previous_manual_ids = (pending_sub or {}).get("line_selection", {}).get("manual_line_ids")
            for kind in ("cash", "mileage"):
                entries = [draft for draft in (manual_drafts or []) if draft.kind == kind]
                if entries or manual_drafts is None:
                    include = previous_manual_ids is None or any(draft.id in previous_manual_ids for draft in entries)
                    option = ui.checkbox(f"Include {kind} expenses", value=include).props("dense")
                    if kind == "cash":
                        cash_option = option
                    else:
                        mileage_option = option

            oracle_number = oracle_name = new_draft = None
            if has_manual_drafts or (r.total_lines > 0 and (r.submittable or pending_sub)):
                if not named_report:
                    oracle_name = ui.input("Oracle report name", placeholder="Client visits").props(
                        "outlined dense",
                    ).classes("w-full mt-4")
                    ui.label(
                        "New drafts shorten long names to fit Oracle and keep today's date. "
                        "Existing drafts keep their saved Purpose."
                    ).classes("text-xs text-slate-500")
                with ui.expansion("Reopen a specific Oracle draft", icon="edit_note").classes("w-full"):
                    ui.label(
                        "Leave the number blank for automatic lookup. If the app can't verify a match, "
                        "you can choose from Oracle's editable drafts."
                    ).classes("text-xs text-slate-500")
                    oracle_number = ui.input("Oracle report number", placeholder="Optional").props(
                        "outlined dense",
                    ).classes("w-full")
                    ui.label(
                        "To find the number yourself, open Expenses Home in Oracle and look in the "
                        "Report Number column under Update Expense Reports."
                    ).classes("text-xs text-slate-500")
                if not pending_sub:
                    new_draft = ui.checkbox("Start a new Oracle draft").props("dense").classes("mt-2")
                    ui.label("Use this to leave existing drafts untouched, even if the app remembers one.").classes(
                        "text-xs text-slate-500"
                    )

            # ---- Action buttons ----
            with ui.row().classes("items-center gap-2 mt-4"):
                if pending_sub:
                    manual_retry = bool(pending_sub.get("manual_only"))
                    can_resume = has_manual_drafts if manual_retry else r.total_lines > 0
                    if can_resume:
                        ui.button(
                            "Resume Submission",
                            icon="replay",
                            on_click=lambda: _do_submit(selected_report_id, report_name, manual_only=manual_retry),
                        ).props("color=warning no-caps unelevated size=sm").classes("action-btn")

                    def _do_discard_submission():
                        svc.discard_pending_submission(selected_report_id)
                        ui.navigate.to(_activity_target("/submit", selected_report_id))

                    ui.button(
                        "Discard & Start Fresh",
                        icon="delete_outline",
                        on_click=_do_discard_submission,
                    ).props("color=negative flat no-caps size=sm").classes("text-xs")
                else:
                    if r.submittable and r.total_lines > 0:
                        ui.button(
                            "Submit Report" if r.ready else f"Submit {r.submittable_lines} Ready",
                            icon="send",
                            on_click=lambda: _do_submit(selected_report_id, report_name),
                        ).props("color=positive no-caps unelevated size=sm").classes("action-btn")
                    elif has_manual_drafts:
                        ui.button(
                            "Submit Report" if not r.total_lines else "Submit cash/mileage only", icon="send",
                            on_click=lambda: _do_submit(selected_report_id, report_name, manual_only=True),
                        ).props("color=positive no-caps unelevated size=sm").classes("action-btn")
                if r.needs_fix and not pending_sub:
                    def _mark_all_receipt_missing():
                        lids = r.no_receipt_line_ids
                        still_missing = svc.get_report_readiness(selected_report_id).no_receipt_line_ids
                        if lids != still_missing:
                            ui.navigate.to(_activity_target("/submit", selected_report_id))
                            return
                        for lid in lids:
                            svc.mark_receipt_missing(lid)
                        ui.notify(
                            f"Marked {len(lids)} item{'s' if len(lids) != 1 else ''} as receipt missing",
                            type="positive",
                        )
                        ui.navigate.to(_activity_target("/submit", selected_report_id))

                    if r.no_receipt_line_ids:
                        ui.button(
                            f"Mark {len(r.no_receipt_line_ids)} without receipts as missing",
                            icon="do_not_disturb",
                            on_click=_mark_all_receipt_missing,
                        ).props("no-caps outline size=sm color=amber").classes("action-btn")
                    review_url = (
                        _activity_target("/matching", selected_report_id, line=r.pending_payment_line_ids[0])
                        if r.pending_payment_line_ids else _activity_target("/matching", selected_report_id, filter="missing")
                    )
                    ui.button(
                        "Fix Matches",
                        icon="build",
                        on_click=lambda _, url=review_url: ui.navigate.to(url),
                    ).props("color=warning no-caps unelevated size=sm").classes("action-btn")
                elif r.missing_justification and not pending_sub:
                    ui.button(
                        "Review Matching", icon="build",
                        on_click=lambda: ui.navigate.to(_activity_target(
                            "/matching", selected_report_id, line=r.missing_justification_line_ids[0],
                        )),
                    ).props("color=warning no-caps unelevated size=sm").classes("action-btn")

                if report:
                    ui.button(
                        "Mark Report as Submitted",
                        icon="check_circle_outline",
                        on_click=lambda: _open_mark_submitted_dialog(selected_report_id, report_name, r.total_lines),
                    ).props("color=negative no-caps flat size=sm")
                    ui.label(
                        "Transactions and attached documents will be removed from this view "
                        "and permanently deleted after 5 days."
                    ).classes("text-xs text-slate-400").style("max-width:340px")
                else:
                    ui.label(
                        "Save one Oracle draft without changing local report assignments. "
                        "Only you can submit it in Oracle."
                    ).classes("text-xs text-slate-500")

        async def _do_submit(report_id: str, report_name: str, *, manual_only: bool = False):
            oracle_report_number = (oracle_number.value or "").strip() if oracle_number is not None else ""
            oracle_report_name = (oracle_name.value or "").strip() if oracle_name is not None else ""
            start_new_draft = new_draft is not None and new_draft.value
            include_cash = cash_option is not None and cash_option.value
            include_mileage = mileage_option is not None and mileage_option.value
            if start_new_draft and oracle_report_number:
                ui.notify("Choose either an Oracle report number or Start a new Oracle draft.", type="negative")
                return
            if manual_only and oracle_report_number:
                ui.notify("Clear the Oracle report number to prepare a cash/mileage-only draft.", type="negative")
                return

            cash_count = sum(draft.kind == "cash" for draft in (manual_drafts or [])) if include_cash else 0
            mileage_count = sum(draft.kind == "mileage" for draft in (manual_drafts or [])) if include_mileage else 0
            if manual_only and not (cash_count or mileage_count):
                ui.notify("Choose at least one available cash or mileage draft.", type="negative")
                return
            details = ""
            if cash_count or mileage_count:
                card_note = "No card charges will be included." if manual_only else "Included with the ready card charges."
                details = f"Cash drafts: {cash_count}. Mileage drafts: {mileage_count}. {card_note}"
            if not await _confirm_oracle_vpn("save the expense report as a draft in Oracle", details=details):
                return
            if not manual_only:
                result = svc.prepare_report_for_submission(report_id)
                if "error" in result:
                    ui.notify(result["error"], type="negative")
                    return
                approved_n = int(result.get("approved", 0) or 0)
                missing_n = int(result.get("receipt_missing_marked", 0) or 0)
                skipped_n = int(result.get("skipped_missing_receipt", 0) or 0) + int(result.get("skipped_pending_payments", 0))
                ready_n = int(result.get("ready_total", approved_n + missing_n) or 0)
                total_n = int(result.get("total", ready_n) or 0)

                detail_bits = [f"{approved_n} receipt(s) approved"]
                if missing_n:
                    detail_bits.append(f"{missing_n} marked receipt missing")
                if skipped_n:
                    detail_bits.append(f"{skipped_n} left out")
                ui.notify(
                    f"{report_name}: {ready_n}/{total_n} card transactions ready "
                    f"({', '.join(detail_bits)}). Opening Oracle…",
                    type="positive", position="right", timeout=4000,
                )
            _trigger_submission_automation(
                report_id, report_name, include_cash=include_cash, include_mileage=include_mileage,
                oracle_report_number=oracle_report_number, oracle_report_name=oracle_report_name,
                start_new_draft=start_new_draft, manual_only=manual_only,
            )

        def _trigger_submission_automation(
            report_id: str, report_name: str, *, include_cash: bool,
            include_mileage: bool, oracle_report_number: str = "", oracle_report_name: str = "",
            start_new_draft: bool = False, manual_only: bool = False,
        ):
            activity_log.emit("step", f"Preparing Oracle report: {report_name}")

            def choose_draft(review: OracleDraftReview) -> str | None:
                choice = _await_oracle_decision("Report Submission", review)
                return choice if isinstance(choice, str) else None

            def _do_submission(on_status, on_recovery):
                result = svc.run_submission(
                    report_id, on_status=on_status, on_recovery=on_recovery,
                    confirm_partial=lambda review: _await_oracle_decision("Report Submission", review) is True,
                    choose_draft=choose_draft,
                    include_cash=include_cash, include_mileage=include_mileage,
                    oracle_report_number=oracle_report_number, oracle_report_name=oracle_report_name,
                    start_new_draft=start_new_draft, manual_only=manual_only,
                )
                manual = result.get("manual_expenses", {})
                for warning in manual.get("warnings", []):
                    on_status(f"REVIEW REQUIRED: {warning}")
                return result

            def _submission_done(result):
                if (excluded := result.get("excluded_card_line_ids")) and not manual_only:
                    ui.notify(
                        f"{len(excluded)} card transaction(s) could not be applied. Review the selection in Oracle.",
                        type="warning", timeout=15000,
                    )
                warnings = result.get("manual_expenses", {}).get("warnings", [])
                if warnings:
                    ui.notify(
                        f"Review required: {len(warnings)} cash/mileage warning(s). "
                        "See Activity and review the entries in Oracle. Local drafts are retained.",
                        type="warning", timeout=15000,
                    )
                if result.get("submitted") is True:
                    number = result.get("oracle_report_number", "")
                    if report_id and named_report:
                        _open_mark_submitted_dialog(
                            report_id, report_name, r.total_lines, oracle_report_number=number,
                        )
                    else:
                        ui.notify(
                            f"Oracle confirmed submission of {number}. To save it in app History, "
                            "select its expenses in a named report and choose Mark Report as Submitted.",
                            type="positive", timeout=15000,
                        )
                elif result.get("saved") is True:
                    ui.notify(
                        "Draft saved. After you submit it in Oracle, choose Mark Report as Submitted "
                        "for the named report in the app.",
                        type="positive", timeout=15000,
                    )

            worker = _run_background(
                "Report Submission",
                _do_submission,
                "Draft saved in Oracle. Review and submit it yourself in Oracle.",
                on_done=_submission_done,
                oracle=True,
                target=_activity_target("/submit", report_id),
            )
            if worker and start_new_draft and new_draft is not None:
                new_draft.set_value(False)

        def _open_mark_submitted_dialog(
            report_id: str, report_name: str, n_lines: int, *, oracle_report_number: str = "",
        ):
            excluded = svc.excluded_report_line_count(report_id)
            keep_docs = {"value": bool(excluded)}
            with ui.dialog() as dlg, ui.card().style(
                "min-width:450px;border-radius:16px;padding:28px"
            ):
                ui.label("Mark Report as Submitted").classes("text-lg font-bold text-slate-800 mb-2")
                with ui.column().classes("gap-2 mb-6"):
                    if oracle_report_number:
                        ui.label(f"Oracle confirmed that {oracle_report_number} was submitted.").classes(
                            "text-sm font-semibold text-emerald-700"
                        )
                    ui.label(
                        f'Mark "{report_name}" as submitted?'
                    ).classes("text-sm text-slate-700")
                    with ui.element("div").style(
                        "background:#fef9e7;border-radius:8px;padding:12px 16px"
                    ):
                        ui.label("What will happen:").classes(
                            "text-xs font-semibold text-amber-800 mb-1"
                        )

                        @ui.refreshable
                        def _outcome_bullets():
                            ui.label(
                                "• A permanent read-only copy of expenses and receipts "
                                "will be saved in History"
                            ).classes("text-xs text-amber-700")
                            ui.label(
                                f"• {n_lines - excluded} transaction(s) will be removed from this view"
                            ).classes("text-xs text-amber-700")
                            if excluded:
                                ui.label(
                                    f"• {excluded} charge(s) skipped by Oracle will stay in Uncategorized. "
                                    "Receipt documents will be kept in case they are shared."
                                ).classes("text-xs text-amber-700")
                            elif keep_docs["value"]:
                                ui.label(
                                    "• Receipt documents will be KEPT and stay available "
                                    "for other expenses"
                                ).classes("text-xs text-amber-700")
                                ui.label(
                                    "• Active transactions are cleaned up after 5 days; "
                                    "History and receipt documents are preserved"
                                ).classes("text-xs text-amber-700")
                            else:
                                ui.label(
                                    "• Archived receipts will be removed from Documents and future scans and matches"
                                ).classes("text-xs text-amber-700")
                                ui.label(
                                    "• Active data is cleaned up after 5 days; "
                                    "the History copy is preserved"
                                ).classes("text-xs text-amber-700")

                        _outcome_bullets()

                    def _on_keep_toggle(e):
                        keep_docs["value"] = bool(e.value)
                        _outcome_bullets.refresh()

                    if not excluded:
                        ui.checkbox(
                            "Keep receipt documents (some expenses reuse the same receipt)",
                            on_change=_on_keep_toggle,
                        ).props("dense").classes("text-sm text-slate-700")

                    ui.label(
                        "You can restore the report from Settings before the 5-day window expires."
                    ).classes("text-xs text-slate-500 italic")

                with ui.row().classes("items-center justify-end gap-3"):
                    ui.button("Cancel", on_click=dlg.close).props("flat no-caps")

                    def _do_mark():
                        try:
                            result = svc.mark_report_submitted(
                                report_id, keep_documents=keep_docs["value"]
                            )
                        except (ValueError, OSError) as exc:
                            ui.notify(f"Could not preserve report history: {exc}", type="negative")
                            return
                        dlg.close()
                        if "error" in result:
                            ui.notify(f"Failed: {result['error']}", type="negative")
                        else:
                            n = result.get("line_count", 0)
                            msg = (
                                f"'{report_name}' marked as submitted — {n} transaction(s) "
                                f"saved in History. Active data will be cleaned up in 5 days."
                            )
                            if result.get("documents_kept"):
                                msg += " Receipt documents will be kept."
                            ui.notify(msg, type="positive")
                            ui.navigate.to("/submit")

                    ui.button("Mark as Submitted", icon="check_circle", on_click=_do_mark).props(
                        "color=primary no-caps unelevated"
                    ).classes("action-btn")
            dlg.open()

        with ui.card().classes("w-full mt-6").style(
            "border-radius:12px;padding:20px;background:var(--bg-surface);border:1px solid var(--border-default)"
        ):
            with ui.row().classes("items-center gap-3"):
                ui.icon("vpn_lock").classes("text-2xl text-amber-600")
                with ui.column().classes("gap-1"):
                    ui.label("VPN Required").classes("font-semibold text-slate-700 text-sm")
                    ui.label(
                        "Turn VPN on before submitting. The Oracle portal requires "
                        "network access through VPN to create expense reports."
                    ).classes("text-xs text-slate-500")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@ui.page("/settings")
def page_settings():
    page_frame("Settings")
    _notify_launch_warnings()

    with ui.element("div").classes("page-container"):
        @ui.refreshable
        def _setup_notice():
            missing = svc.missing_credentials()
            if not missing:
                return
            missing_html = ", ".join(f"<b>{m}</b>" for m in missing)
            ui.html(f"""
            <div style="
                background:linear-gradient(135deg,#eff6ff,#f5f3ff);
                border:2px solid #3b82f6;border-radius:16px;
                padding:24px 28px;margin-bottom:24px;max-width:640px;
            ">
              <div style="display:flex;align-items:center;gap:12px;margin-bottom:8px">
                <span class="material-icons" style="color:#3b82f6;font-size:1.5rem">info</span>
                <span style="font-size:1.05rem;font-weight:700;color:#1e3a5f">
                  Connect Oracle to get started
                </span>
              </div>
              <div style="color:#475569;font-size:0.9rem;line-height:1.6;padding-left:36px">
                Required for Oracle: {missing_html}. Save these under Oracle settings.
                Receipt AI is optional and can be set up later.
              </div>
            </div>
            """)

        def _notify_save(section: str, warnings: list[str]) -> None:
            if warnings:
                for warning in warnings:
                    ui.notify(warning, type="warning", timeout=8000)
            else:
                ui.notify(f"{section} settings saved", type="positive")

        @ui.refreshable
        def _receipt_ai_settings():
            current = svc.get_settings()
            ui.label("Receipt AI (optional)").classes("text-base font-bold")
            ui.label(
                "Set up either provider, both, or neither. You can also wait until your first scan or match. "
                "The app never switches providers on its own."
            ).classes("text-sm").style("color:var(--text-muted)")

            panel_classes = "w-full min-w-0 gap-3 rounded-lg p-4"
            panel_style = "border:1px solid var(--border-default);scroll-margin-top:6rem"
            with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 gap-3 w-full"):
                with ui.column().classes(panel_classes).style(panel_style).props(
                    'id="receipt-ai-local" role=group aria-label="Local Qwen setup"'
                ):
                    ui.label("Local Qwen").classes("text-lg font-bold")
                    _receipt_ai_notice("local", use=None)
                    ui.label(
                        f"{local_qwen.LOCAL_MODEL_NAME} reads photos, PDFs, and HTML receipts. "
                        "Verify extracted fields and matches."
                    ).classes("text-sm").style("color:var(--text-muted)")
                    supported = local_qwen.local_qwen_supported()
                    installed = supported and local_qwen.local_qwen_installed(svc.app_dir)
                    install_status = ui.label(
                        ("Local Qwen installed." if installed else "Local Qwen not installed.") if supported
                        else "This computer does not support the local Qwen runtime."
                    ).classes("text-sm font-semibold").props("role=status")

                    async def _install_model():
                        if not await _confirm_qwen_setup():
                            return

                        def installed_model(seconds: float):
                            if not install_status.is_deleted:
                                install_status.set_text(
                                    f"Local Qwen installed. Test scan: {seconds:.1f} seconds including startup."
                                )
                                install_button.set_text("Repair local Qwen")
                            _receipt_ai_run_hint.refresh()

                        cancelled = threading.Event()
                        _run_background(
                            "Qwen setup",
                            lambda on_status: local_qwen.install_local_qwen(
                                svc.app_dir, on_status=on_status, cancel_check=cancelled.is_set,
                            ),
                            "", target=_activity_target("/settings"), cancel_event=cancelled, on_done=installed_model,
                        )

                    install_button = ui.button(
                        "Repair local Qwen" if installed else f"Install local Qwen ({local_qwen.LOCAL_MODEL_DOWNLOAD_GB:.1f} GB)",
                        icon="download", on_click=_install_model,
                    ).props("outline no-caps")
                    if not supported:
                        install_button.disable()
                    elif _is_task_running("Qwen setup"):
                        def refresh_install_status():
                            if _is_task_running("Qwen setup"):
                                return
                            install_timer.cancel()
                            if local_qwen.local_qwen_installed(svc.app_dir):
                                install_status.set_text("Local Qwen installed.")
                                install_button.set_text("Repair local Qwen")

                        install_timer = ui.timer(0.5, refresh_install_status)

                with ui.column().classes(panel_classes).style(panel_style).props(
                    'id="receipt-ai-openai" role=group aria-label="OpenAI setup"'
                ):
                    ui.label("OpenAI").classes("text-lg font-bold")
                    _receipt_ai_notice("openai", use=None)
                    has_key = current["openai_key_set"]
                    key_status = ui.label(
                        f"OpenAI API key saved ({current['openai_key_hint']})" if has_key else "OpenAI API key needed."
                    ).classes("text-sm font-semibold").props("role=status")
                    if has_key:
                        replace_key_input = ui.input(label="Replace OpenAI API key", password=True).classes("w-full").props(
                            'outlined dense readonly aria-haspopup="dialog" input-class=cursor-pointer'
                        ).style("pointer-events:auto")
                    key_input = ui.input(
                        label="OpenAI API key", password=True, password_toggle_button=True,
                    ).classes("w-full").props('outlined dense clearable autocomplete="new-password"').style(
                        "pointer-events:auto"
                    )
                    if has_key:
                        key_input.set_visibility(False)
                        with ui.dialog().props('aria-label="Replace OpenAI API key"') as clear_dialog, ui.card().classes(
                            "w-full max-w-md gap-4 rounded-xl p-6"
                        ):
                            ui.label("Replace OpenAI API key?").classes("text-lg font-bold")
                            ui.label(
                                "Continuing clears the saved OpenAI API key immediately. It cannot be recovered "
                                "from this app. Enter and save a new key to use OpenAI again."
                            ).classes("text-sm")

                            def _clear_openai_key():
                                nonlocal has_key
                                if error := svc.clear_openai_key():
                                    ui.notify(error, type="negative", timeout=8000)
                                    return
                                has_key = False
                                clear_dialog.close()
                                key_status.set_text("OpenAI API key needed.")
                                replace_key_input.delete()
                                key_input.set_visibility(True)
                                _receipt_ai_run_hint.refresh()
                                ui.notify("Saved OpenAI API key cleared", type="positive")

                            with ui.row().classes("w-full justify-end gap-2"):
                                ui.button("Cancel", on_click=clear_dialog.close).props("flat no-caps autofocus")
                                ui.button("Clear saved key", on_click=_clear_openai_key).props(
                                    "no-caps unelevated color=negative"
                                )

                        replace_key_input.on("click", clear_dialog.open).on("keydown.enter", clear_dialog.open)
                    ui.link("Get an API key from OpenAI", "https://platform.openai.com/api-keys", new_tab=True)
                    openai_model_input = ui.input(
                        label="Model", value=current["openai_model"],
                    ).classes("w-full").props("outlined dense clearable").style("pointer-events:auto")

            ui.label("Default receipt AI provider").classes("text-sm font-bold mt-2")
            mode = ui.toggle(_RECEIPT_AI_LABELS, value=current["receipt_mode"]).props(
                'no-caps aria-label="Default receipt AI provider"'
            )
            ask_every_time = ui.switch("Ask me every time", value=current["receipt_ai_ask_every_time"])
            ui.label(
                "On: choose a provider before each run. Off: use the default without a prompt when it is ready. "
                "You can still choose Change next to a run action."
            ).classes("text-xs").style("color:var(--text-muted)")
            mode.on_value_change(lambda: ask_every_time.set_value(True))

            def _save_receipt_ai():
                selected = mode.value
                if selected not in _RECEIPT_AI_LABELS:
                    ui.notify("Choose a default receipt AI provider.", type="warning")
                    return
                try:
                    warnings = svc.save_settings(
                        receipt_mode=selected,
                        receipt_ai_ask_every_time=ask_every_time.value,
                        openai_key=(key_input.value or None) if not has_key else None,
                        openai_model=openai_model_input.value,
                    )
                except OSError as exc:
                    activity_log.emit("warning", f"Could not save receipt AI settings: {exc}")
                    ui.notify("Could not save receipt AI settings. Try again.", type="negative")
                    return
                _notify_save("Receipt AI", warnings)
                _receipt_ai_settings.refresh()
                _receipt_ai_run_hint.refresh()

            with ui.row().classes("w-full items-center justify-between gap-2"):
                ui.button("What is sent to AI?", on_click=_receipt_ai_privacy_dialog).props(
                    'flat no-caps color=primary aria-haspopup="dialog"'
                )
                ui.button("Save Receipt AI Settings", icon="save", on_click=_save_receipt_ai).props(
                    "no-caps unelevated color=primary"
                ).classes("action-btn")

        @ui.refreshable
        def _oracle_settings():
            current = svc.get_settings()
            ui.label("Oracle Expense Portal").classes("text-base font-bold text-slate-800 mb-4")

            oracle_url_input = ui.input(
                label="Portal URL",
                value=current["oracle_url"],
            ).classes("w-full mb-3").props('outlined dense clearable')
            oracle_url_input.style("pointer-events:auto")

            approver_input = ui.input(
                label="Approver (display name in Oracle)",
                value=current.get("approver", ""),
                placeholder='e.g. John Richard Smith → "Smith, John Richard"',
            ).classes("w-full mb-3").props('outlined dense clearable')
            approver_input.style("pointer-events:auto")

            nav_label_input = ui.input(
                label="Navigator menu label (iExpenses folder name)",
                value=current.get("nav_menu_label", ""),
                placeholder='e.g. "NIC iExpenses" — leave blank for default',
            ).classes("w-full").props('outlined dense clearable')
            nav_label_input.style("pointer-events:auto")

            expense_types_input = ui.textarea(
                "Oracle expense types", value="\n".join(current["portal_expense_types"]),
            ).classes("w-full mt-3").props("outlined autogrow")
            ui.label(
                "Paste the exact labels from your Oracle Expense Type dropdown, one per line. "
                "The app also refreshes this list when it reads the dropdown during a report run."
            ).classes("text-xs text-slate-500")

            ui.label(
                "Optional saved sign-in: stored only in your system keychain, never in settings files. "
                "Used once per browser launch on the saved HTTPS portal only. "
                "Complete MFA or redirected SSO manually in the browser."
            ).classes("text-xs text-slate-500 mt-2")
            if current["oracle_login_error"]:
                ui.label(current["oracle_login_error"]).classes("text-sm text-red-600")
                if sys.platform == "darwin":
                    ui.button("Retry Keychain access", on_click=_enable_secure_storage).props("flat no-caps")
            if current["oracle_login_rejected"]:
                ui.label(
                    "Oracle rejected the saved sign-in. Enter your current password below "
                    "to re-enable automatic login."
                ).classes("text-sm text-red-600")
            elif current["oracle_login_saved"]:
                ui.label("Oracle sign-in saved in the system keychain.").classes("text-sm text-green-700")
            oracle_username_input = ui.input(
                label="Oracle username (optional)", value=current["oracle_username"],
            ).classes("w-full mt-3").props("outlined dense")
            oracle_password_input = ui.input(
                label="Replace Oracle password" if current["oracle_login_saved"] else "Oracle password",
                password=True, password_toggle_button=True,
                placeholder="Leave blank to keep saved password" if current["oracle_login_saved"] else "",
            ).classes("w-full mt-3").props('outlined dense autocomplete="new-password"')

            def _forget_oracle():
                error = keychain_credentials.delete_oracle_credentials()
                if error:
                    ui.notify(error, type="negative", timeout=8000)
                    return
                ui.notify("Saved Oracle sign-in removed", type="positive")
                _oracle_settings.refresh()

            if current["oracle_login_saved"]:
                ui.button("Forget saved sign-in", on_click=_forget_oracle).props("flat no-caps color=negative")

            def _save_oracle():
                warnings = svc.save_settings(
                    oracle_url=oracle_url_input.value,
                    approver=approver_input.value or "",
                    nav_menu_label=nav_label_input.value,
                    portal_expense_types=(expense_types_input.value or "").splitlines(),
                    oracle_username=oracle_username_input.value or "",
                    oracle_password=oracle_password_input.value or None,
                )
                _notify_save("Oracle", warnings)
                _oracle_settings.refresh()
                _setup_notice.refresh()

            ui.button("Save Oracle Settings", icon="save", on_click=_save_oracle).props(
                "no-caps unelevated color=primary"
            ).classes("action-btn self-end")

        _setup_notice()
        ui.html('<div class="section-title">Settings</div>')
        ui.html('<div class="section-subtitle">Credentials and configuration</div>')
        if keychain_credentials.is_keychain_access_gated():
            ui.button(
                "Enable secure storage", icon="vpn_key",
                on_click=_enable_secure_storage,
            ).props("flat no-caps").classes("mb-3")

        with ui.card().classes("w-full mb-6").style(
            "border-radius:16px;padding:32px;max-width:640px"
        ).props('role=region aria-label="Oracle settings"'):
            _oracle_settings()

        with ui.card().classes("w-full mb-6").style(
            "border-radius:16px;padding:clamp(16px,4vw,32px);max-width:800px"
        ).props('role=region aria-label="Receipt AI settings"'):
            _receipt_ai_settings()

        vendor_memory_settings(svc)

        with ui.card().classes("w-full mb-6").style(
            "border-radius:16px;padding:32px;max-width:640px"
        ).props('role=region aria-label="Usage reporting settings"'):
            ui.label("Usage reporting (optional)").classes("text-base font-bold")
            ui.label(
                "Off by default. Before starting a report, share only the estimated minutes saved "
                "and whether this is the first report shared by this installation. No identifiers "
                "or expense details are sent, and only totals are stored."
            ).classes("text-sm").style("color:var(--text-muted)")
            try:
                collector_configured = usage_endpoint() is not None
            except ValueError as exc:
                collector_configured = False
                ui.label(str(exc)).classes("text-sm text-red-600")
            if not collector_configured:
                ui.label("No private collector is configured. Nothing will be sent.").classes("text-sm")
            opted_in = svc.shares_anonymous_usage()
            share_usage = ui.checkbox("Share anonymous usage", value=opted_in)

            def _save_usage():
                if share_usage.value and not collector_configured:
                    ui.notify("No private collector is configured.", type="warning")
                    return
                try:
                    warnings = svc.save_settings(share_anonymous_usage=share_usage.value)
                except OSError as exc:
                    activity_log.emit("warning", f"Could not save usage reporting settings: {exc}")
                    ui.notify("Could not save usage reporting settings. Try again.", type="negative")
                    return
                _notify_save("Usage reporting", warnings)

            save_usage = ui.button("Save Usage Reporting Settings", icon="save", on_click=_save_usage).props(
                "no-caps unelevated color=primary"
            ).classes("action-btn self-end")
            if not collector_configured and not opted_in:
                share_usage.disable()
                save_usage.disable()

        # ---- Factory reset ----
        with ui.card().classes("w-full mt-8").style(
            "border-radius:16px;padding:32px;max-width:640px"
        ):
            with ui.row().classes("items-center gap-3 mb-2"):
                ui.icon("restart_alt").classes("text-xl text-red-600")
                ui.label("Factory Reset").classes(
                    "text-base font-bold text-slate-800"
                )
            ui.label(
                "Delete all documents, transactions, matches, settings, and "
                "cached data. Your AI provider keys and saved Oracle sign-in will also be removed from "
                "the system keychain. This cannot be undone."
            ).classes("text-xs text-slate-500 mb-4")

            def _confirm_reset():
                with ui.dialog() as confirm_dlg, ui.card().style(
                    "min-width:400px;max-width:480px;border-radius:16px;padding:28px"
                ):
                    ui.label("Reset everything?").classes(
                        "text-lg font-bold text-slate-800 mb-2"
                    )
                    ui.label(
                        "All data will be permanently deleted and the app "
                        "will return to its initial state. This action cannot "
                        "be undone."
                    ).classes("text-sm text-slate-600 mb-4")
                    with ui.row().classes("items-center justify-end gap-2 w-full"):
                        ui.button("Cancel", on_click=confirm_dlg.close).props(
                            "flat no-caps"
                        )

                        def _do_reset():
                            confirm_dlg.close()
                            if activity_log.get_state()["local_model"]:
                                ui.notify("Finish or cancel Qwen before resetting the app.", type="warning")
                                return
                            try:
                                svc.reset_all_data()
                            except RuntimeError as exc:
                                ui.notify(str(exc), type="negative", timeout=8000)
                                return
                            ui.notify(
                                "All data has been reset.",
                                type="positive",
                                timeout=4000,
                            )
                            ui.timer(
                                0.5,
                                lambda: ui.navigate.to("/settings"),
                                once=True,
                            )

                        ui.button(
                            "Reset Everything",
                            icon="delete_forever",
                            on_click=_do_reset,
                        ).props("no-caps unelevated color=negative")
                confirm_dlg.open()

            ui.button(
                "Reset to Defaults",
                icon="restart_alt",
                on_click=_confirm_reset,
            ).props("no-caps outline color=negative")

        # ---- Pending deletions ----
        svc.purge_expired()
        pending = svc.get_pending_deletions()

        with ui.card().classes("w-full mt-8").style(
            "border-radius:16px;padding:32px;max-width:800px"
        ):
            with ui.row().classes("items-center gap-3 mb-4"):
                ui.icon("schedule").classes("text-xl text-amber-600")
                ui.label("Reports Pending Deletion").classes(
                    "text-base font-bold text-slate-800"
                )

            if not pending:
                with ui.element("div").style(
                    "background:var(--bg-surface);border-radius:8px;padding:20px;text-align:center"
                ):
                    ui.label("No reports pending deletion.").classes(
                        "text-sm text-slate-400"
                    )
            else:
                ui.label(
                    "These reports have been marked as submitted. They will be "
                    "removed from active storage when the countdown expires; "
                    "read-only History copies are retained. You can restore the "
                    "active reports before that without changing History."
                ).classes("text-xs text-slate-500 mb-4")

                pending_container = ui.column().classes("w-full gap-3")

                def _render_pending():
                    pending_container.clear()
                    current_pending = svc.get_pending_deletions()
                    if not current_pending:
                        with pending_container:
                            with ui.element("div").style(
                                "background:var(--bg-surface);border-radius:8px;padding:20px;text-align:center"
                            ):
                                ui.label("No reports pending deletion.").classes(
                                    "text-sm text-slate-400"
                                )
                        return

                    with pending_container:
                        for item in current_pending:
                            rid = item.get("report_id", "")
                            name = item.get("report_name", "Untitled")
                            n_lines = len(item.get("line_ids", []))
                            n_files = len(item.get("receipt_files", []))
                            marked_at = item.get("marked_at", "")[:10]
                            delete_after = item.get("delete_after", "")[:10]

                            try:
                                da = datetime.fromisoformat(item.get("delete_after", ""))
                                remaining = da - datetime.now(timezone.utc)
                                days_left = max(0, remaining.days)
                                hours_left = max(0, remaining.seconds // 3600)
                                if days_left > 0:
                                    time_str = f"{days_left}d {hours_left}h remaining"
                                elif hours_left > 0:
                                    time_str = f"{hours_left}h remaining"
                                else:
                                    time_str = "Expiring soon"
                            except (ValueError, TypeError):
                                time_str = ""

                            with ui.element("div").style(
                                "background:#fffbeb;border:1px solid #fde68a;"
                                "border-radius:10px;padding:14px 18px"
                            ):
                                with ui.row().classes(
                                    "items-center justify-between w-full"
                                ):
                                    with ui.column().classes("gap-1"):
                                        ui.label(name).classes(
                                            "font-semibold text-slate-800 text-sm"
                                        )
                                        with ui.row().classes("items-center gap-3"):
                                            ui.label(
                                                f"{n_lines} transaction{'s' if n_lines != 1 else ''}"
                                            ).classes("text-xs text-slate-500")
                                            ui.label(
                                                f"{n_files} document{'s' if n_files != 1 else ''}"
                                            ).classes("text-xs text-slate-500")
                                            ui.label(f"Marked {marked_at}").classes(
                                                "text-xs text-slate-400"
                                            )
                                        if time_str:
                                            ui.html(
                                                f'<span style="display:inline-flex;align-items:center;gap:4px;'
                                                f'background:#fef3c7;color:#92400e;padding:2px 10px;border-radius:999px;'
                                                f'font-size:0.7rem;font-weight:600;margin-top:2px">'
                                                f'<span class="material-icons" style="font-size:12px">schedule</span>'
                                                f"{_esc(time_str)}</span>"
                                            )

                                    def _do_restore(report_id=rid, report_name=name):
                                        result = svc.restore_report(report_id)
                                        if "error" in result:
                                            ui.notify(
                                                f"Restore failed: {result['error']}",
                                                type="negative",
                                            )
                                        else:
                                            ui.notify(
                                                f"'{report_name}' restored successfully.",
                                                type="positive",
                                            )
                                            _render_pending()

                                    ui.button(
                                        "Restore",
                                        icon="restore",
                                        on_click=lambda _, r=rid, n=name: _do_restore(r, n),
                                    ).props(
                                        "no-caps unelevated color=primary size=sm"
                                    ).classes("action-btn")

                _render_pending()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _kill_existing_on_port(port: int) -> None:
    """Kill any process already listening on *port* so we can bind cleanly."""
    import signal
    import subprocess

    # Windows reuses the desktop server. Never taskkill a listener by port.
    if sys.platform == "win32":
        return

    try:
        result = subprocess.run(
            ["lsof", "-ti", f":{port}"],
            capture_output=True, text=True, timeout=5,
        )
        pids = {int(p) for p in result.stdout.split() if p.strip().isdigit()}
        pids.discard(os.getpid())
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    except Exception:
        pass


if __name__ == "__main__":
    _kill_existing_on_port(8080)

if __name__ in {"__main__", "__mp_main__"}:
    from web.macos_single_process_webview import (
        patch_nicegui_server_run,
        patch_nicegui_skip_process_pool_on_frozen_macos,
        use_embedded_webview,
    )

    patch_nicegui_skip_process_pool_on_frozen_macos()
    patch_nicegui_server_run()
    _native = os.environ.get("EXPENSE_AUTOMATOR_NATIVE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    _kw = {
        "title": "Expense Automator",
        "port": 8080,
        "reload": False,
        "favicon": "💰",
    }
    if use_embedded_webview():
        ui.run(**_kw, show=False, native=False, host="127.0.0.1")
    elif _native:
        ui.run(**_kw, native=True, window_size=(1280, 800))
    else:
        ui.run(**_kw, show=True)
