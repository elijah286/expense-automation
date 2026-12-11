"""Thread-safe activity log for real-time UI terminal updates."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LogEntry:
    timestamp: float
    category: str
    message: str
    task_name: str = ""


class ActivityLog:
    """Global singleton — background threads write, UI timers read."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[LogEntry] = []
        self._active_task: str = ""
        self._active_target: str = ""
        self._active_worker: threading.Thread | None = None
        self._active_status: str = ""
        self._progress: float | None = None
        self._progress_label: str = ""
        self._processing_items: set[str] = set()
        self._cancel_requested: bool = False
        self._cancel_event: threading.Event | None = None

    def emit(self, category: str, message: str, task_name: str = "") -> None:
        with self._lock:
            if self._active_worker is threading.current_thread():
                self._active_status = message
            self._entries.append(LogEntry(
                timestamp=time.time(),
                category=category,
                message=message,
                task_name=task_name or self._active_task,
            ))

    def set_active_task(
        self, name: str, target: str = "", *, worker: threading.Thread | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        with self._lock:
            self._active_task = name
            self._active_target = target
            self._active_worker = worker
            self._active_status = ""
            self._progress = None
            self._progress_label = ""
            self._cancel_requested = False
            self._cancel_event = cancel_event

    def clear_active_task(self) -> None:
        with self._lock:
            if self._active_worker not in (None, threading.current_thread()):
                return
            self._active_task = ""
            self._active_target = ""
            self._active_worker = None
            self._active_status = ""
            self._progress = None
            self._progress_label = ""
            self._processing_items.clear()
            self._cancel_requested = False
            self._cancel_event = None

    def set_progress(self, progress: float | None, label: str = "") -> None:
        with self._lock:
            if self._active_worker not in (None, threading.current_thread()):
                return
            self._progress = min(max(progress, 0.0), 1.0) if progress is not None else None
            self._progress_label = label

    def mark_item_processing(self, item_id: str) -> None:
        with self._lock:
            self._processing_items.add(item_id)

    def mark_item_done(self, item_id: str) -> None:
        with self._lock:
            self._processing_items.discard(item_id)

    def get_entries_since(self, after_index: int = 0) -> tuple[list[LogEntry], int]:
        with self._lock:
            return list(self._entries[after_index:]), len(self._entries)

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_task": self._active_task,
                "active_target": self._active_target,
                "active_status": self._active_status,
                "local_model": self._cancel_event is not None,
                "cancel_requested": self._cancel_requested,
                "progress": self._progress,
                "progress_label": self._progress_label,
                "total_entries": len(self._entries),
                "processing_items": set(self._processing_items),
            }

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    # -- Cancellation support --

    def request_cancel(self) -> None:
        with self._lock:
            self._cancel_requested = True
            if self._cancel_event is not None:
                self._cancel_event.set()

    def is_cancel_requested(self) -> bool:
        with self._lock:
            return self._cancel_requested or (self._cancel_event is not None and self._cancel_event.is_set())

    def clear_cancel(self) -> None:
        with self._lock:
            self._cancel_requested = False


activity_log = ActivityLog()
