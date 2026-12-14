import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from download.server import app


class ImpactCollectorTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.db = Path(storage.name) / "impact.sqlite3"
        settings = patch.dict(
            os.environ, IMPACT_STORAGE_DIR=str(self.db.parent), RAILWAY_PUBLIC_DOMAIN="", RAILWAY_TCP_PROXY_DOMAIN="",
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
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall(),
                             [("impact_totals",)])
            self.assertEqual(db.execute("SELECT * FROM impact_totals").fetchall(), [(1, 2, 3, 75)])
        self.assertEqual(self.client.get("/api/impact/v1").status_code, 405)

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

    def test_writes_are_disabled_without_storage_or_on_public_railway(self):
        for config in (
            {"IMPACT_STORAGE_DIR": ""},
            {"RAILWAY_PUBLIC_DOMAIN": "custom.example.test"},
            {"RAILWAY_TCP_PROXY_DOMAIN": "test.proxy.rlwy.net"},
        ):
            with self.subTest(config=config), patch.dict(os.environ, config):
                response = self.client.post("/api/impact/v1", json={"first_use": True, "estimated_minutes": 25})
                self.assertEqual(response.status_code, 503)
        self.assertFalse(self.db.exists())
