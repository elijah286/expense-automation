"""Verify receipt drops and picker uploads in an isolated browser session."""

import base64
import io
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image
from playwright.sync_api import expect, sync_playwright


_SERVER = """
import sys
from pathlib import Path
import web.env_paths
root = Path(sys.argv[1])
web.env_paths.user_data_dir = lambda: root
import web.app as module
from web.service import ExpenseService
module.svc = ExpenseService(root)
module.svc.credentials_ready = lambda: (root / 'setup-complete').exists()
module._schedule_keychain_consent_if_needed = lambda: None
module._launch_splash = lambda: None
module._ensure_update_check = lambda: None
report = module.svc.create_expense_report_group('Travel')
image = (root / 'fixture.png').read_bytes()
paths = [module.svc.import_uploaded_content(f'old-{i:02}.png', image) for i in range(24)]
module.svc.assign_receipts_to_report(paths, report.id)
(root / 'report-id').write_text(report.id, encoding='utf-8')
module.ui.run(host='127.0.0.1', port=int(sys.argv[2]), show=False, reload=False)
"""


class DocumentImportBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.data_dir = Path(temp.name)
        cls.setup_marker = cls.data_dir / "setup-complete"
        cls.setup_marker.touch()
        image = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image, format="PNG")
        cls.image = image.getvalue()
        (cls.data_dir / "fixture.png").write_bytes(cls.image)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.base = f"http://127.0.0.1:{port}"
        log = (cls.data_dir / "server.log").open("w+")
        cls.addClassCleanup(log.close)
        server = subprocess.Popen(
            [sys.executable, "-c", _SERVER, str(cls.data_dir), str(port)],
            cwd=Path(__file__).resolve().parents[1], stdout=log, stderr=log,
        )

        def stop_server():
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=10)

        cls.addClassCleanup(stop_server)
        for _ in range(100):
            if server.poll() is not None:
                break
            try:
                with urllib.request.urlopen(cls.base + "/documents", timeout=1):
                    break
            except urllib.error.HTTPError as error:
                log.seek(0)
                raise RuntimeError(f"Could not load Documents:\n{log.read()}") from error
            except (urllib.error.URLError, TimeoutError):
                time.sleep(0.1)
        else:
            raise RuntimeError("The Documents test server did not start")
        log.seek(0)
        if server.poll() is not None or not (cls.data_dir / "report-id").exists():
            raise RuntimeError(log.read())

        cls.report_id = (cls.data_dir / "report-id").read_text(encoding="utf-8")
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 720}, color_scheme="light")
        self.addCleanup(self.page.close)
        self.page.route("**/*", lambda route: route.continue_()
                        if route.request.url.startswith(self.base + "/") else route.abort())

    def _drop_files(self, *names):
        transfer = self.page.evaluate_handle(
            """([names, image]) => {
                const transfer = new DataTransfer();
                const bytes = Uint8Array.from(atob(image), char => char.charCodeAt(0));
                for (const name of names) transfer.items.add(new File([bytes], name));
                return transfer;
            }""",
            [names, base64.b64encode(self.image).decode("ascii")],
        )
        try:
            for event in ("dragenter", "dragover", "drop"):
                self.page.locator(".page-container").first.dispatch_event(event, {"dataTransfer": transfer})
        finally:
            transfer.dispose()

    def _expect_highlighted(self, *names):
        highlighted = self.page.locator(".receipt-import-highlight .receipt-card")
        expect(highlighted).to_have_count(len(names))
        for name in names:
            row = highlighted.filter(has=self.page.get_by_text(name, exact=True))
            expect(row).to_have_css("background-color", "rgb(239, 246, 255)")
            expect(row).to_be_in_viewport(ratio=0.9)

    def test_drop_from_transactions_keeps_report_and_reveals_imported_batch(self):
        self.page.goto(f"{self.base}/transactions?report={self.report_id}")
        self._drop_files("dropped-a.png", "dropped-b.png", "not-a-receipt.txt")

        expect(self.page).to_have_url(f"{self.base}/documents?report={self.report_id}")
        self._expect_highlighted("dropped-a.png", "dropped-b.png")
        expect(self.page.get_by_text("1 file was not added.", exact=False)).to_be_visible()
        self.page.reload()
        expect(self.page.get_by_text("dropped-a.png", exact=True)).to_be_visible()
        expect(self.page.get_by_text("dropped-b.png", exact=True)).to_be_visible()
        expect(self.page.locator(".receipt-import-highlight")).to_have_count(0)

    def test_picker_reveals_the_new_copy_not_an_existing_document_with_the_same_name(self):
        self.page.goto(f"{self.base}/documents?report={self.report_id}")
        expect(self.page.get_by_text("old-23.png", exact=True)).not_to_be_in_viewport()
        with self.page.expect_file_chooser(timeout=5000) as picker:
            self.page.get_by_role("button", name="Add Files", exact=True).click()
        picker.value.set_files({"name": "old-00.png", "mimeType": "image/png", "buffer": self.image})

        self._expect_highlighted("old-00_1.png")
        expect(self.page.get_by_text("old-00.png", exact=True)).not_to_be_in_viewport()

    def test_drop_from_history_reveals_documents_without_oracle_setup(self):
        self.setup_marker.unlink()
        self.addCleanup(self.setup_marker.touch)
        self.page.goto(self.base + "/history")
        self._drop_files("not-a-receipt.txt")
        expect(self.page.get_by_text("Only images or PDFs can be added.", exact=True)).to_be_visible()
        expect(self.page).to_have_url(self.base + "/history")

        self._drop_files("without-setup.png")
        expect(self.page).to_have_url(self.base + "/documents")
        self._expect_highlighted("without-setup.png")

        self.page.goto(self.base + "/documents?report=__uncategorized__")
        self._drop_files("uncategorized.png")
        expect(self.page).to_have_url(self.base + "/documents")
        self._expect_highlighted("uncategorized.png")


if __name__ == "__main__":
    unittest.main()
