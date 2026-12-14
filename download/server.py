"""
Expense Automator — Download landing page.

Lightweight Flask server that serves a public download page.
Deployed on Railway.
"""

import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from flask import Flask, render_template, request
import urllib.request
import json

app = Flask(__name__)

_GITHUB_REPO = "elijah286/expense-automation"
_release_cache: dict[str, object] = {"version": None, "macos_url": None, "windows_url": None, "ts": 0}
_CACHE_TTL = 300  # 5 minutes


def _fetch_latest_release() -> dict[str, str]:
    """Return version + asset URLs from the latest GitHub release (cached)."""
    now = time.time()
    if _release_cache["version"] and (now - _release_cache["ts"]) < _CACHE_TTL:
        return _release_cache

    try:
        url = f"https://api.github.com/repos/{_GITHUB_REPO}/releases/latest"
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
            tag = data.get("tag_name", "").lstrip("v")
            macos_url = ""
            windows_url = ""
            for asset in data.get("assets", []):
                name = asset.get("name", "")
                dl = asset.get("browser_download_url", "")
                if name.endswith(".dmg"):
                    macos_url = dl
                elif name.endswith(".exe"):
                    windows_url = dl
            if tag:
                _release_cache["version"] = tag
                _release_cache["macos_url"] = macos_url
                _release_cache["windows_url"] = windows_url
                _release_cache["ts"] = now
    except Exception:
        pass

    return _release_cache


def _read_version() -> str:
    """Return the version of the latest published GitHub release."""
    info = _fetch_latest_release()
    if info["version"]:
        return info["version"]
    return _read_version_file()


def _read_version_file() -> str:
    if env_version := os.environ.get("APP_VERSION"):
        return env_version.strip()

    possible_paths = [
        Path(__file__).resolve().parent.parent / "VERSION",
        Path("/app/VERSION"),
        Path.cwd() / "VERSION",
    ]

    for path in possible_paths:
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8").strip()
        except Exception:
            pass

    return "unknown"


@app.route("/")
def index():
    info = _fetch_latest_release()
    return render_template(
        "index.html",
        app_version=_read_version(),
        macos_url=info.get("macos_url") or "",
        windows_url=info.get("windows_url") or "",
    )


@app.route("/macos-setup")
def macos_setup():
    """Show macOS setup instructions and start the download automatically."""
    info = _fetch_latest_release()
    return render_template(
        "macos-setup.html",
        app_version=_read_version(),
        macos_url=info.get("macos_url") or "",
    )


@app.route("/health")
def health():
    return {"status": "ok"}


@app.post("/api/impact/v1")
def record_impact():
    storage = os.environ.get("IMPACT_STORAGE_DIR", "").strip()
    if not storage or os.environ.get("RAILWAY_PUBLIC_DOMAIN") or os.environ.get("RAILWAY_TCP_PROXY_DOMAIN"):
        return "", 503
    directory = Path(storage)
    if not directory.is_absolute() or not directory.is_dir():
        app.logger.error("The usage collector needs an existing absolute storage directory.")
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
        with closing(sqlite3.connect(directory / "impact.sqlite3", timeout=1.0)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS impact_totals (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    installations INTEGER NOT NULL,
                    reports_started INTEGER NOT NULL,
                    estimated_minutes INTEGER NOT NULL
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
    except sqlite3.Error as exc:
        app.logger.error("Could not persist usage totals (%s).", type(exc).__name__)
        return "", 503
    return "", 204, {"Cache-Control": "no-store"}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
