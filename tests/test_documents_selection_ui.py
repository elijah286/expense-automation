"""Exercise bulk selection on a large Documents list in Chromium."""

from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from playwright.sync_api import expect, sync_playwright


_RECEIPT_COUNT = 299
_SERVER = """
import sys
from pathlib import Path
from threading import Thread
from PIL import Image
import web.env_paths
root = Path(sys.argv[1])
web.env_paths.user_data_dir = lambda: root
import web.app as module
from expense_lines_cache import save_analyses_snapshot
from web.service import ExpenseService
module.svc = ExpenseService(root)
module.svc.credentials_ready = lambda: True
module._schedule_keychain_consent_if_needed = lambda: None
module._launch_splash = lambda: None
# Report a launched job without running the rescan or refreshing the results.
module._run_background = lambda *args, **kwargs: Thread()
image = Image.new("RGB", (20, 30), "white")
analyses = []
for i in range(int(sys.argv[3])):
    path = root / f"receipt-{i:03d}.png"
    image.save(path)
    vendor = "Cafe" if i < 3 else "Hotel"
    analyses.append({"source_file": str(path), "vendor": f"{vendor} {i:03d}",
                     "total_amount": "12.50", "currency": "USD", "confidence": 0.99})
save_analyses_snapshot(root, analyses)
module.ui.run(host="127.0.0.1", port=int(sys.argv[2]), show=False, reload=False)
"""


class DocumentsSelectionBrowserTests(unittest.TestCase):
    @contextmanager
    def _documents_page(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            with open(Path(temp) / "server.log", "w+") as log:
                server = subprocess.Popen(
                    [sys.executable, "-c", _SERVER, temp, str(port), str(_RECEIPT_COUNT)],
                    cwd=root, stdout=log, stderr=log,
                    env={**os.environ, "PYTHONPATH": str(root), "OPENAI_API_KEY": "synthetic-api-key"},
                )
                try:
                    base = f"http://127.0.0.1:{port}"
                    for _ in range(100):
                        if server.poll() is not None:
                            log.seek(0)
                            self.fail(log.read())
                        try:
                            with urllib.request.urlopen(base + "/settings", timeout=1) as response:
                                self.assertEqual(response.status, 200)
                            break
                        except (urllib.error.URLError, TimeoutError):
                            time.sleep(0.1)
                    else:
                        log.seek(0)
                        self.fail(f"Isolated Documents server did not start:\n{log.read()}")
                    with sync_playwright() as pw:
                        browser = pw.chromium.launch(headless=True)
                        page = browser.new_page(viewport={"width": 1440, "height": 1000})
                        page.route("**/*", lambda route: route.continue_()
                                   if route.request.url.startswith(base) else route.abort())
                        errors = []
                        page.on("pageerror", lambda exc: errors.append(str(exc)))
                        page.goto(base + "/documents")
                        page.wait_for_function("window.did_handshake === true")
                        yield page
                        self.assertEqual(errors, [])
                finally:
                    server.terminate()
                    server.wait(timeout=10)

    def test_select_all_and_deselect_keep_receipt_rows_mounted(self):
        with self._documents_page() as page:
            rows = page.locator(".receipt-card")
            checked_rows = rows.locator('[role="checkbox"][aria-checked="true"]')
            select_all = page.get_by_role("checkbox", name="Select all receipts", exact=True)
            drawer = page.locator(".detail-side-drawer")
            expect(rows).to_have_count(_RECEIPT_COUNT)
            row_ids = rows.evaluate_all("(rows) => rows.map(row => row.id)")

            select_all.click()
            expect(checked_rows).to_have_count(_RECEIPT_COUNT)
            expect(drawer.get_by_text(f"{_RECEIPT_COUNT} documents selected", exact=True)).to_be_visible()
            self.assertTrue(
                rows.evaluate_all("(rows) => rows.map(row => row.id)") == row_ids,
                "Selecting all re-created the receipt rows",
            )
            page.get_by_role("button", name="Delete", exact=True).click()
            expect(page.get_by_role("dialog")).to_contain_text(f"Remove {_RECEIPT_COUNT} receipts")
            page.get_by_role("button", name="Cancel", exact=True).click()

            select_all.click()
            expect(checked_rows).to_have_count(0)
            expect(page.get_by_text(f"{_RECEIPT_COUNT} selected", exact=True)).to_be_hidden()
            self.assertTrue(
                rows.evaluate_all("(rows) => rows.map(row => row.id)") == row_ids,
                "Deselecting all re-created the receipt rows",
            )

    def test_filtered_selection_stays_in_sync_with_bulk_actions(self):
        with self._documents_page() as page:
            rows = page.locator(".receipt-card")
            checked_rows = rows.locator('[role="checkbox"][aria-checked="true"]')
            select_all = page.get_by_role("checkbox", name="Select all receipts", exact=True)
            expect(rows).to_have_count(_RECEIPT_COUNT)
            search = page.get_by_placeholder("Search receipts…")
            search.click()
            search.fill("Cafe")
            expect(rows).to_have_count(3, timeout=15000)

            rows.first.get_by_role("checkbox").click()
            expect(select_all).to_have_attribute("aria-checked", "mixed")
            drawer = page.locator(".detail-side-drawer")
            expect(drawer.get_by_label("Vendor", exact=True)).to_have_value("Cafe 000")

            select_all.click()
            expect(checked_rows).to_have_count(3)
            expect(page.get_by_text("3 selected", exact=True)).to_be_visible()
            drawer.get_by_role("button", name="Clear selection", exact=True).click()
            expect(checked_rows).to_have_count(0)
            expect(select_all).to_have_attribute("aria-checked", "false")

            select_all.click()
            drawer.get_by_role("button", name="Rescan selected", exact=True).click()
            consent = page.get_by_role("dialog", name="Receipt AI data sharing")
            expect(consent).to_contain_text("rescan 3 receipts")
            consent.get_by_role("button", name="Continue with OpenAI", exact=True).click()
            expect(checked_rows).to_have_count(0)
            expect(select_all).to_have_attribute("aria-checked", "false")
