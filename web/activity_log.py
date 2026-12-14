"""Thread-safe activity log for real-time UI terminal updates."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal


ReceiptScanState = Literal["queued", "scanning"]


@dataclass(frozen=True)
class ActivitySummary:
    headline: str
    guidance: str = ""
    details_label: str = "Technical details"


def summarize_activity(
    category: str, message: str, task_name: str = "", *, oracle_step: str = "",
) -> ActivitySummary:
    """Keep the full message for diagnosis. Only the summary goes in the status banner."""
    first = message.strip().partition("\n")[0].strip()
    if oracle_step:
        # Playwright wraps errors raised by our own in-page validation.
        first = re.sub(r"^(?:Page|Frame)\.evaluate: Error: ", "", first)
    # The same card counts can describe a paused operation or an automatic skip.
    if first.startswith(("Step 2:", "REVIEW REQUIRED: Oracle lists")) or category == "error":
        counts = re.search(r"Oracle lists (\d+) card transactions\. (\d+) of (\d+) requested charges matched", first)
        if counts:
            _, matched, requested = map(int, counts.groups())
            remaining = requested - matched
            charges = "charge" if remaining == 1 else "charges"
            if category == "error" or oracle_step:
                return ActivitySummary(
                    f"Oracle could match only {matched} of {requested} charges." if matched else
                    f"None of the {requested} requested charges matched in Oracle.",
                    "Check the card account and saved reports in Oracle. Cancel and refresh Transactions if needed.",
                    "View unmatched charges",
                )
            if "Skipping " in first:
                return ActivitySummary(
                    f"Continuing with {matched} of {requested} charges.",
                    f"{remaining} unavailable {charges} will stay in the app.",
                    "View skipped charges",
                )
            return ActivitySummary(
                f"Review {remaining} unmatched {charges} before continuing.",
                details_label="View unmatched charges",
            )
        selected = re.search(r"Step 2: selected (\d+)/(\d+) transactions", first)
        if selected and category == "error":
            return ActivitySummary(
                f"Oracle matched {selected[1]} of {selected[2]} requested charges.",
                "Check the card account and saved reports in Oracle for the remaining charges.",
            )

    if category not in ("error", "warning") and not oracle_step:
        return ActivitySummary(message)
    if oracle_step:
        if oracle_step.startswith("Attachments:"):
            return ActivitySummary(
                "Oracle hasn’t confirmed the receipt upload.",
                f"Check the attachment for {oracle_step.split(':', 1)[1].strip()} in Oracle before retrying.",
            )
        if "Oracle displays an Error banner" in first:
            return ActivitySummary("Oracle needs a correction.", "Check the error at the top of the Oracle page.")
        if first.startswith("Could not load Oracle in Chromium"):
            return ActivitySummary("Couldn’t connect to Oracle.", "Check your VPN and the Oracle address in Settings.")
        if first.startswith("Oracle changed the transaction"):
            return ActivitySummary("The card list changed in Oracle.", "Try again to check the updated list.")
        if "timeout" in first.lower() or "timed out" in first.lower():
            return ActivitySummary("Oracle took too long to respond.", "Check that the Oracle page has loaded, then try again.")

    # Preserve actionable prose, but keep browser traces, selectors and data
    # dumps behind the disclosure even when they fit on a single line.
    technical = re.search(
        r"Traceback \(|\b(?:Page|Frame|Locator|BrowserType)\.\w+:|(?:^|\s)\w+_\w+=|"
        r"""net::ERR_|\b(?:TimeoutError|RuntimeError|ConnectionError):|\bhttps?://|\{["']""",
        first,
    )
    if not technical and len(first) <= 140 and not oracle_step:
        return ActivitySummary(first or "No error message was provided.")
    title, _, rest = first.partition(". ")
    if title and len(title) <= 115 and not technical:
        return ActivitySummary(title + ("." if rest else ""), rest if len(rest) <= 150 else "")
    if oracle_step:
        return ActivitySummary(
            "Oracle couldn’t continue preparing the report." if oracle_step == "Report wizard" else
            f"Oracle paused during {oracle_step}.",
            "Check the open Oracle window for a message before trying again.",
        )
    title = f"{task_name} could not finish." if task_name and category == "error" else (
        "This operation could not finish." if category == "error" else "An update needs your attention."
    )
    return ActivitySummary(title, "Open the details below to check what happened.")


@dataclass(frozen=True)
class LogEntry:
    timestamp: float
    category: str
    message: str
    task_name: str = ""
    receipt_path: str | None = None
    summary: ActivitySummary | None = None


@dataclass
class _TaskActivity:
    name: str = ""
    target: str = ""
    status: str = ""
    progress: float | None = None
    progress_label: str = ""
    phase: str = ""
    processing_items: set[str] = field(default_factory=set)
    waiting_items: tuple[str, ...] = ()
    receipt_scans: dict[str, ReceiptScanState] = field(default_factory=dict)
    cancel_requested: bool = False
    cancel_event: threading.Event | None = None


class ActivityLog:
    """Global singleton — background threads write, UI timers read."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[LogEntry] = []
        self._tasks: dict[threading.Thread, _TaskActivity] = {}
        self._idle = _TaskActivity()

    def _visible_task(self) -> _TaskActivity:
        # Show the newest running task, then reveal earlier work as it finishes.
        return next(reversed(self._tasks.values()), self._idle)

    def _calling_task(self) -> _TaskActivity:
        return self._tasks.get(threading.current_thread(), self._visible_task())

    def emit(
        self, category: str, message: str, task_name: str = "", *, receipt_path: str | None = None,
        summary: ActivitySummary | None = None,
    ) -> None:
        with self._lock:
            task = self._tasks.get(threading.current_thread())
            name = task_name or (task or self._visible_task()).name
            summary = summary or summarize_activity(category, message, name)
            if task is not None:
                task.status = summary.headline
            self._entries.append(LogEntry(
                timestamp=time.time(),
                category=category,
                message=message,
                task_name=name,
                summary=summary,
                receipt_path=receipt_path,
            ))

    def set_active_task(
        self, name: str, target: str = "", *, worker: threading.Thread | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        with self._lock:
            self._tasks[worker or threading.current_thread()] = _TaskActivity(
                name=name, target=target, cancel_event=cancel_event,
            )

    def clear_active_task(self) -> None:
        with self._lock:
            self._tasks.pop(threading.current_thread(), None)
            if not self._tasks:
                self._idle = _TaskActivity()

    def set_progress(self, progress: float | None, label: str = "", *, phase: str = "") -> None:
        with self._lock:
            task = self._tasks.get(threading.current_thread(), self._idle)
            task.progress = min(max(progress, 0.0), 1.0) if progress is not None else None
            task.progress_label = label
            task.phase = phase

    def mark_item_processing(self, item_id: str) -> None:
        with self._lock:
            self._calling_task().processing_items.add(item_id)

    def mark_item_done(self, item_id: str) -> None:
        with self._lock:
            self._calling_task().processing_items.discard(item_id)

    def set_waiting_items(self, item_ids: list[str]) -> None:
        with self._lock:
            self._calling_task().waiting_items = tuple(item_ids)

    def set_receipt_scan_queue(self, paths: list[str]) -> None:
        with self._lock:
            if task := self._tasks.get(threading.current_thread()):
                task.receipt_scans = {path: "queued" for path in paths}

    def set_receipt_scan_state(self, path: str, state: ReceiptScanState | None) -> None:
        with self._lock:
            if task := self._tasks.get(threading.current_thread()):
                if state is None:
                    task.receipt_scans.pop(path, None)
                else:
                    task.receipt_scans[path] = state

    def get_receipt_scans(self) -> dict[str, ReceiptScanState]:
        with self._lock:
            return {path: state for task in self._tasks.values() for path, state in task.receipt_scans.items()}

    @contextmanager
    def processing(self, *item_ids: str) -> Iterator[None]:
        with self._lock:
            task = self._calling_task()
            added = set(item_ids) - task.processing_items
            task.processing_items.update(added)
        try:
            yield
        finally:
            with self._lock:
                task.processing_items.difference_update(added)

    def get_entries_since(self, after_index: int = 0) -> tuple[list[LogEntry], int]:
        with self._lock:
            return list(self._entries[after_index:]), len(self._entries)

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            task = self._visible_task()
            processing_items = task.processing_items.copy()
            for other in self._tasks.values():
                processing_items.update(other.processing_items)
            return {
                "active_task": task.name,
                "active_target": task.target,
                "active_status": task.status,
                "local_model": task.cancel_event is not None,
                "cancel_requested": task.cancel_requested,
                "progress": task.progress,
                "progress_label": task.progress_label,
                "phase": task.phase,
                "total_entries": len(self._entries),
                "processing_items": processing_items,
                "waiting_items": task.waiting_items,
            }

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    # -- Cancellation support --

    def request_cancel(self) -> None:
        with self._lock:
            task = self._visible_task()
            task.cancel_requested = True
            if task.cancel_event is not None:
                task.cancel_event.set()

    def is_cancel_requested(self) -> bool:
        with self._lock:
            task = self._calling_task()
            return task.cancel_requested or (task.cancel_event is not None and task.cancel_event.is_set())

    def clear_cancel(self) -> None:
        with self._lock:
            self._calling_task().cancel_requested = False


activity_log = ActivityLog()
