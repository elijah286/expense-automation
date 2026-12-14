from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx

from web.activity_log import activity_log


def usage_endpoint() -> httpx.URL | None:
    configured = os.environ.get("EXPENSE_AUTOMATOR_IMPACT_URL", "").strip()
    if not configured:
        return None
    try:
        endpoint = httpx.URL(configured)
    except httpx.InvalidURL as exc:
        raise ValueError("Usage reporting URL is invalid.") from exc
    if (endpoint.scheme != "https" or not endpoint.host or endpoint.userinfo
            or endpoint.fragment or endpoint.raw_path != b"/api/impact/v1"):
        raise ValueError("Usage reporting requires an HTTPS collector URL ending in /api/impact/v1.")
    host = endpoint.host.rstrip(".")
    if host == "railway.app" or host.endswith((".railway.app", ".rlwy.net")):
        raise ValueError("Usage reporting cannot use Railway's public edge, which logs source IPs.")
    return endpoint


def report_submission_start(app_dir: Path, report_id: str, *, estimated_minutes: int) -> None:
    try:
        endpoint = usage_endpoint()
        if endpoint is None:
            return
        with closing(sqlite3.connect(app_dir / "usage_reporting.sqlite3", timeout=0.5)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS reported_reports (report_id TEXT NOT NULL PRIMARY KEY)")
            claim = db.execute(
                "INSERT INTO reported_reports (report_id) VALUES (?) ON CONFLICT (report_id) DO NOTHING",
                (report_id,),
            )
            if claim.rowcount == 0:
                return
            first_use = db.execute("SELECT 1 FROM reported_reports LIMIT 1 OFFSET 1").fetchone() is None

        # Commit the local claim before sending: no identifier or retry is needed after a lost response.
        response = httpx.post(
            endpoint, json={"first_use": first_use, "estimated_minutes": estimated_minutes},
            headers={"User-Agent": "ExpenseAutomator-Impact", "Accept-Encoding": "identity"},
            timeout=1.5, follow_redirects=False, trust_env=False,
        )
        if response.status_code == 204:
            return
        failure = f"HTTP {response.status_code}"
    except (sqlite3.Error, OSError, ValueError, httpx.RequestError) as exc:
        failure = type(exc).__name__
    activity_log.emit("warning", f"Usage report was not confirmed ({failure}). Oracle submission will continue.")
