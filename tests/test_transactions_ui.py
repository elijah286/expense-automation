"""Exercise transaction range selection in Chromium with synthetic rows."""

import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


_SERVER = """
import sys
from pathlib import Path
import web.env_paths
web.env_paths.user_data_dir = lambda: Path(sys.argv[1])
from web import app as module
from web.service import TransactionRow

module.page_frame = lambda *_: None
module.svc.get_transactions = lambda: [
    TransactionRow(line_id=str(i), merchant=merchant, amount="10.00")
    for i, merchant in enumerate((
        "Delta Trip", "Bravo Trip", "Charlie Shop", "Alpha Cafe", "Echo Trip", "Foxtrot Trip",
    ))
]
module.ui.run(host="127.0.0.1", port=int(sys.argv[2]), show=False, reload=False)
"""


class TransactionsBrowserTests(unittest.TestCase):
    def test_shift_click_uses_visible_order_and_keeps_other_selections(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            url = f"http://127.0.0.1:{port}/transactions"
            with open(Path(temp) / "server.log", "w+") as log:
                server = subprocess.Popen(
                    [sys.executable, "-c", _SERVER, temp, str(port)],
                    cwd=root, stdout=log, stderr=log,
                )
                try:
                    for _ in range(100):
                        if server.poll() is not None:
                            break
                        try:
                            with urllib.request.urlopen(url, timeout=1):
                                break
                        except (urllib.error.URLError, TimeoutError):
                            time.sleep(0.1)
                    else:
                        self.fail("Isolated Transactions server did not start")
                    if server.poll() is not None:
                        log.seek(0)
                        self.fail(log.read())

                    with sync_playwright() as pw:
                        browser = pw.chromium.launch(headless=True)
                        page = browser.new_page(viewport={"width": 1440, "height": 1000})
                        page.goto(url)
                        page.wait_for_function("window.did_handshake === true")

                        def checkbox(merchant):
                            return page.get_by_text(merchant, exact=True).locator("xpath=../..").get_by_role("checkbox")

                        page.get_by_text("Merchant", exact=True).click()
                        expect(page.get_by_text("Merchant ▲", exact=True)).to_be_visible()
                        checkbox("Alpha Cafe").click()
                        checkbox("Echo Trip").click()
                        checkbox("Bravo Trip").press("Space")
                        expect(page.get_by_text("3 selected", exact=True)).to_be_visible()
                        checkbox("Echo Trip").click(modifiers=["Shift"])
                        expect(page.get_by_text("5 selected", exact=True)).to_be_visible()
                        for merchant in ("Alpha Cafe", "Bravo Trip", "Charlie Shop", "Delta Trip", "Echo Trip"):
                            expect(checkbox(merchant)).to_be_checked()
                        expect(checkbox("Foxtrot Trip")).not_to_be_checked()

                        page.get_by_role("button", name="Deselect", exact=True).click()
                        search = page.get_by_placeholder("Search transactions…")
                        search.fill("Trip")
                        expect(page.get_by_text("4 of 6 transactions", exact=True)).to_be_visible()
                        checkbox("Foxtrot Trip").click(modifiers=["Shift"])
                        expect(page.get_by_text("1 selected", exact=True)).to_be_visible()
                        checkbox("Bravo Trip").click(modifiers=["Shift"])
                        expect(page.get_by_text("4 selected", exact=True)).to_be_visible()
                        expect(page.get_by_role("checkbox").first).to_be_checked()
                        search.fill("")
                        expect(checkbox("Charlie Shop")).not_to_be_checked()
                        expect(checkbox("Alpha Cafe")).not_to_be_checked()

                        select_all = page.get_by_role("checkbox").first
                        select_all.click()
                        expect(page.get_by_text("6 selected", exact=True)).to_be_visible()
                        select_all.click()
                        expect(page.get_by_text("6 selected", exact=True)).to_have_count(0)
                        expect(checkbox("Bravo Trip")).not_to_be_checked()
                        browser.close()
                finally:
                    server.terminate()
                    server.wait(timeout=10)
