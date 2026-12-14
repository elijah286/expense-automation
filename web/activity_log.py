"""Thread-safe activity log for real-time UI terminal updates."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal


ReceiptScanState = Literal["queued", "scanning"]


@dataclass(frozen=True)
class LogEntry:
    timestamp: float
    category: str
    message: str
    task_name: str = ""
    receipt_path: str | None = None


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
    ) -> None:
        with self._lock:
            task = self._tasks.get(threading.current_thread())
            if task is not None:
                task.status = message
            self._entries.append(LogEntry(
                timestamp=time.time(),
                category=category,
                message=message,
                task_name=task_name or (task or self._visible_task()).name,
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
