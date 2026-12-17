"""Single server per user and port for the packaged Windows app."""

from __future__ import annotations

import errno
import http.client
import json
from pathlib import Path
from typing import BinaryIO


def acquire_server_lock(directory: Path, port: int) -> BinaryIO | None:
    """Return a process-lifetime lock, or None if another launch owns it."""
    import msvcrt

    handle = (directory / f"desktop-{port}.lock").open("a+b")
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        handle.close()
        if exc.errno == errno.EACCES:
            return None
        raise
    return handle


def server_ready(port: int, *, allow_starting: bool = True) -> bool:
    """Probe only our loopback endpoint, without creating a NiceGUI page or using a proxy."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/api/desktop-ready")
        response = conn.getresponse()
        if response.status != 200:
            return False
        state = json.loads(response.read(512))
        return (isinstance(state, dict) and state.get("app") == "expense-automator"
                and (allow_starting or state.get("starting") is False))
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        conn.close()
