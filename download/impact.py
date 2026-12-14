"""Private usage collection and batched, aggregate-only publication."""

from __future__ import annotations

import hmac
import http.client
import json
import logging
import os
import re
import sqlite3
import time
import urllib.request
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlsplit

from flask import Blueprint, request

routes = Blueprint("usage_impact", __name__)
_logger = logging.getLogger(__name__)
_SUMMARY_PATH = "/internal/impact/v1/summary"
_BATCH_SIZE = 10
_NO_STORE = {"Cache-Control": "no-store"}


class ImpactSummary(TypedDict):
    installations: int
    estimated_hours: int


def _database_path() -> Path | None:
    storage = os.environ.get("IMPACT_STORAGE_DIR", "").strip()
    if (not storage or os.environ.get("IMPACT_PRIVATE_INGRESS_VERIFIED") != "1"
            or os.environ.get("RAILWAY_PUBLIC_DOMAIN") or os.environ.get("RAILWAY_TCP_PROXY_DOMAIN")):
        return None
    directory = Path(storage)
    if not directory.is_absolute() or not directory.is_dir():
        _logger.error("The usage collector needs an existing absolute storage directory.")
        return None
    return directory / "impact.sqlite3"


@routes.post("/api/impact/v1")
def record_impact():
    path = _database_path()
    if path is None:
        return "", 503

    if not request.is_json:
        return "", 415
    if request.content_length is None:
        return "", 411
    if request.content_length > 256:
        return "", 413
    event = request.get_json(silent=True)
    if not isinstance(event, dict) or event.keys() != {"first_use", "estimated_minutes"}:
        return "", 400
    first_use, minutes = event["first_use"], event["estimated_minutes"]
    if type(first_use) is not bool or type(minutes) is not int or not 0 <= minutes <= 10_000:
        return "", 400

    try:
        with closing(sqlite3.connect(path, timeout=1.0)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS impact_totals (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    installations INTEGER NOT NULL,
                    reports_started INTEGER NOT NULL,
                    estimated_minutes INTEGER NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS impact_publication (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    installations INTEGER NOT NULL,
                    reports_started INTEGER NOT NULL,
                    estimated_hours INTEGER NOT NULL
                )
            """)
            db.execute("""
                INSERT INTO impact_totals (id, installations, reports_started, estimated_minutes)
                VALUES (1, ?, 1, ?)
                ON CONFLICT (id) DO UPDATE SET
                    installations = installations + excluded.installations,
                    reports_started = reports_started + excluded.reports_started,
                    estimated_minutes = estimated_minutes + excluded.estimated_minutes
            """, (int(first_use), minutes))
            db.execute("""
                INSERT INTO impact_publication (id, installations, reports_started, estimated_hours)
                SELECT id, installations / :batch * :batch, reports_started, estimated_minutes / 60
                FROM impact_totals WHERE installations >= :batch
                ON CONFLICT (id) DO UPDATE SET
                    installations = excluded.installations,
                    reports_started = excluded.reports_started,
                    estimated_hours = excluded.estimated_hours
                WHERE excluded.reports_started - impact_publication.reports_started >= :batch
            """, {"batch": _BATCH_SIZE})
    except sqlite3.Error as exc:
        _logger.error("Could not persist usage totals (%s).", type(exc).__name__)
        return "", 503
    return "", 204, _NO_STORE


def _valid_summary_token(token: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{64}", token) is not None


@routes.get(_SUMMARY_PATH)
def published_impact():
    token = os.environ.get("IMPACT_SUMMARY_TOKEN", "").strip()
    if not _valid_summary_token(token) or not hmac.compare_digest(
        request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode(),
    ):
        return "", 404, _NO_STORE
    path = _database_path()
    if path is None:
        return "", 404, _NO_STORE
    if not path.is_file():
        return "", 204, _NO_STORE

    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'impact_publication'").fetchone():
                return "", 204, _NO_STORE
            row = db.execute("SELECT installations, estimated_hours FROM impact_publication WHERE id = 1").fetchone()
    except sqlite3.Error as exc:
        _logger.error("Could not read the published usage totals (%s).", type(exc).__name__)
        return "", 503, _NO_STORE
    if row is None:
        return "", 204, _NO_STORE
    installations, hours = row
    return {"installations": installations, "estimated_hours": hours}, 200, _NO_STORE


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_summary_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def landing_impact() -> ImpactSummary | None:
    url = os.environ.get("IMPACT_SUMMARY_URL", "").strip()
    if not url:
        return None
    token = os.environ.get("IMPACT_SUMMARY_TOKEN", "").strip()
    return _load_summary(url, token, int(time.monotonic() // 300))


@lru_cache(maxsize=1)
def _load_summary(url: str, token: str, _cache_interval: int) -> ImpactSummary | None:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        private_http = parsed.scheme == "http" and host and host.endswith(".railway.internal")
        if (not host or (parsed.scheme != "https" and not private_http) or parsed.path != _SUMMARY_PATH
                or parsed.username is not None or parsed.query or parsed.fragment or not _valid_summary_token(token)):
            _logger.warning("Usage summary needs a valid URL and token on the landing service.")
            return None
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        req.add_unredirected_header("Authorization", f"Bearer {token}")
        with _summary_opener.open(req, timeout=1.0) as response:
            if response.status == 204:
                return None
            if response.status != 200:
                raise ValueError("Unexpected summary status")
            raw = response.read(257)
        if len(raw) > 256:
            raise ValueError("Oversized usage summary")
        data = json.loads(raw)
        if not isinstance(data, dict) or data.keys() != {"installations", "estimated_hours"}:
            raise ValueError("Unexpected summary shape")
        installations, hours = data["installations"], data["estimated_hours"]
        if (type(installations) is not int or installations < _BATCH_SIZE or installations % _BATCH_SIZE
                or type(hours) is not int or hours < 0):
            raise ValueError("Invalid usage totals")
        return {"installations": installations, "estimated_hours": hours}
    except (OSError, ValueError, http.client.HTTPException) as exc:
        _logger.warning("Could not load the published usage summary (%s).", type(exc).__name__)
        return None
