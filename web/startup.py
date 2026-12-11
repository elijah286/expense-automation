"""Thread-safe status for the background launch setup."""

from __future__ import annotations

import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class LaunchProgress:
    message: str
    detail: str
    fraction: float | None = None


_lock = threading.Lock()
_progress: LaunchProgress | None = None
_warnings: list[str] = []


def set_progress(message: str, detail: str, *, fraction: float | None = None) -> None:
    global _progress
    with _lock:
        _progress = LaunchProgress(message, detail, fraction)


def get_progress() -> LaunchProgress | None:
    with _lock:
        return _progress


def finish_setup() -> None:
    global _progress
    with _lock:
        _progress = None


def warn(message: str) -> None:
    with _lock:
        _warnings.append(message)


def take_warnings() -> list[str]:
    with _lock:
        warnings = _warnings.copy()
        _warnings.clear()
        return warnings
