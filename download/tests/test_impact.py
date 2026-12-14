import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import URLError
from unittest.mock import patch

from download.impact import _load_summary
from download.server import app

_SUMMARY_PATH = "/internal/impact/v1/summary"
_TOKEN = "a" * 64
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}


class ImpactCollectorTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.db = Path(storage.name) / "impact.sqlite3"
        settings = patch.dict(
            os.environ, IMPACT_STORAGE_DIR=str(self.db.parent), IMPACT_PRIVATE_INGRESS_VERIFIED="1",
            IMPACT_SUMMARY_TOKEN=_TOKEN, RAILWAY_PUBLIC_DOMAIN="", RAILWAY_TCP_PROXY_DOMAIN="",
        )
        settings.start()
        self.addCleanup(settings.stop)
        self.client = app.test_client()

    def test_persists_only_running_totals_without_a_public_read_endpoint(self):
        for first_use, minutes in ((True, 25), (False, 50), (True, 0)):
            response = app.test_client().post(
                "/api/impact/v1", json={"first_use": first_use, "estimated_minutes": minutes},
                environ_overrides={"REMOTE_ADDR": "192.0.2.10"},
            )
            self.assertEqual(response.status_code, 204)

        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall(),
                             [("impact_publication",), ("impact_totals",)])
            self.assertEqual(db.execute("SELECT * FROM impact_totals").fetchall(), [(1, 2, 3, 75)])
            self.assertEqual(db.execute("SELECT * FROM impact_publication").fetchall(), [])
        self.assertEqual(self.client.get("/api/impact/v1").status_code, 405)

    def test_summary_releases_rounded_totals_only_after_installation_and_report_batches(self):
        def send(first_use, minutes=25):
            response = self.client.post("/api/impact/v1", json={"first_use": first_use, "estimated_minutes": minutes})
            self.assertEqual(response.status_code, 204)

        self.assertEqual(self.client.get(_SUMMARY_PATH, headers=_HEADERS).status_code, 204)
        self.assertFalse(self.db.exists())
        for _ in range(9):
            send(True)
        send(False, 44)
        self.assertEqual(self.client.get(_SUMMARY_PATH, headers=_HEADERS).status_code, 204)

        send(True)
        first = self.client.get(_SUMMARY_PATH, headers=_HEADERS)
        self.assertEqual(first.json, {"installations": 10, "estimated_hours": 4})
        self.assertEqual(self.client.get(_SUMMARY_PATH).status_code, 404)
        self.assertEqual(self.client.get(_SUMMARY_PATH, headers={"Authorization": "Bearer wrong"}).status_code, 404)
        with patch.dict(os.environ, RAILWAY_PUBLIC_DOMAIN="example.test"):
            self.assertEqual(self.client.get(_SUMMARY_PATH, headers=_HEADERS).status_code, 404)

        send(True)
        for _ in range(8):
            send(False)
        self.assertEqual(app.test_client().get(_SUMMARY_PATH, headers=_HEADERS).json, first.json)
        send(False)
        self.assertEqual(self.client.get(_SUMMARY_PATH, headers=_HEADERS).json,
                         {"installations": 10, "estimated_hours": 9})

    def test_rejects_extra_fields_malformed_values_and_large_bodies(self):
        for payload in (
            {"first_use": True, "estimated_minutes": 25, "report_id": "local-only"},
            {"first_use": 1, "estimated_minutes": 25},
            {"first_use": True, "estimated_minutes": True},
            {"first_use": False, "estimated_minutes": -1},
            {"first_use": False, "estimated_minutes": 10_001},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post("/api/impact/v1", json=payload).status_code, 400)
        malformed = self.client.post("/api/impact/v1", data="{", content_type="application/json")
        self.assertEqual(malformed.status_code, 400)
        oversized = self.client.post("/api/impact/v1", json={"first_use": True, "estimated_minutes": "x" * 256})
        self.assertEqual(oversized.status_code, 413)
        self.assertFalse(self.db.exists())

    def test_writes_require_storage_and_verified_ingress_off_public_railway(self):
        for config in (
            {"IMPACT_STORAGE_DIR": ""},
            {"IMPACT_PRIVATE_INGRESS_VERIFIED": ""},
            {"RAILWAY_PUBLIC_DOMAIN": "custom.example.test"},
            {"RAILWAY_TCP_PROXY_DOMAIN": "test.proxy.rlwy.net"},
        ):
            with self.subTest(config=config), patch.dict(os.environ, config):
                response = self.client.post("/api/impact/v1", json={"first_use": True, "estimated_minutes": 25})
                self.assertEqual(response.status_code, 503)
        self.assertFalse(self.db.exists())


class LandingImpactTests(unittest.TestCase):
    def setUp(self):
        _load_summary.cache_clear()
        self.addCleanup(_load_summary.cache_clear)
        settings = patch.dict(
            os.environ, IMPACT_SUMMARY_URL=f"http://collector.railway.internal:8080{_SUMMARY_PATH}",
            IMPACT_SUMMARY_TOKEN=_TOKEN, RAILWAY_PUBLIC_DOMAIN="example.test",
        )
        settings.start()
        self.addCleanup(settings.stop)
        release = patch("download.server._fetch_latest_release", return_value={
            "version": "1.17.4", "macos_url": "", "windows_url": "https://example.test/installer.exe",
        })
        release.start()
        self.addCleanup(release.stop)
        self.client = app.test_client()

    def test_landing_renders_the_private_summary_without_exposing_its_url_or_token(self):
        summary = io.BytesIO(b'{"installations": 1230, "estimated_hours": 42}')
        summary.status = 200
        with patch("download.impact._summary_opener.open", return_value=summary) as fetch:
            page = self.client.get("/").get_data(as_text=True)
            self.assertEqual(self.client.get("/").get_data(as_text=True), page)
        fetch.assert_called_once()
        req = fetch.call_args.args[0]
        self.assertEqual(req.full_url, os.environ["IMPACT_SUMMARY_URL"])
        self.assertEqual(req.unredirected_hdrs, _HEADERS)
        self.assertIn('href="#impact"', page)
        self.assertIn('Reporting installations</dt><dd>1,230+', page)
        self.assertIn('Estimated hours saved</dt><dd>42+', page)
        self.assertNotIn(_TOKEN, page)
        self.assertNotIn(_SUMMARY_PATH, page)

    def test_landing_omits_impact_but_keeps_downloads_when_summary_is_disabled_or_unavailable(self):
        for url in ("", "http://example.test" + _SUMMARY_PATH):
            with self.subTest(url=url), patch.dict(os.environ, IMPACT_SUMMARY_URL=url):
                with patch("download.impact._summary_opener.open") as fetch:
                    response = self.client.get("/")
                fetch.assert_not_called()
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(b'id="impact"', response.data)
                self.assertIn(b"Download for Windows", response.data)

        for status, body in ((204, b""), (200, b'{"installations": 9, "estimated_hours": 42}')):
            with self.subTest(status=status, body=body):
                _load_summary.cache_clear()
                summary = io.BytesIO(body)
                summary.status = status
                with patch("download.impact._summary_opener.open", return_value=summary):
                    response = self.client.get("/")
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(b'id="impact"', response.data)
                self.assertIn(b"Download for Windows", response.data)

        _load_summary.cache_clear()
        with patch("download.impact._summary_opener.open", side_effect=URLError("unavailable")):
            response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'href="#impact"', response.data)
        self.assertIn(b"Download for macOS", response.data)
