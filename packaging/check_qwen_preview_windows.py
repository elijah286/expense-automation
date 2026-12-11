import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import expect, sync_playwright


def main() -> None:
    project = Path(__file__).resolve().parents[1]
    version = (project / "VERSION").read_text().strip()
    installer = project / "dist" / f"ExpenseAutomator_Setup_{version}.exe"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        root = Path(temp)
        home, installed = root / "home", root / "installed"
        app_dir = home / ".expense-automator"
        app_dir.mkdir(parents=True)
        receipt = root / "synthetic.png"
        image = Image.new("RGB", (880, 480), "white")
        ImageDraw.Draw(image).multiline_text(
            (32, 32), "SAMPLE MARKET\nPurchase Date: 2026-03-19\nTOTAL USD 18.50",
            font=ImageFont.load_default(size=48), fill="black", spacing=28,
        )
        image.save(receipt)
        (app_dir / "state.json").write_text(json.dumps({"receipt_paths": [str(receipt)]}))
        (app_dir / "settings.json").write_text(json.dumps({
            "oracle_url": "https://oracle.example.test", "approver": "Synthetic", "receipt_mode": "local",
        }))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), OPENAI_API_KEY="",
                   NICEGUI_PORT=str(port), EXPENSE_AUTOMATOR_NATIVE="0",
                   EXPENSE_AUTOMATOR_USE_BROWSER="1", BROWSER="none")
        try:
            subprocess.run(
                [str(installer), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                 f"/DIR={installed}", f"/LOG={root / 'install.log'}"],
                check=True, timeout=180, env=env,
            )
            exe = installed / "ExpenseAutomator.exe"
            assert exe.is_file(), "Installer did not lay down the native Windows executable"
            assert not list(installed.rglob("*.gguf")), "Model weights should not be bundled"
            for _ in range(90):
                try:
                    with urlopen(base + "/settings", timeout=2) as response:
                        if response.status == 200:
                            break
                except URLError:
                    time.sleep(1)
            else:
                raise RuntimeError("The installed Windows app did not start")

            print(f"Installed and started Expense Automator {version} on Windows", flush=True)
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                page.goto(base + "/settings", wait_until="domcontentloaded")
                expect(page.get_by_text("BETA: On-device receipt processing", exact=True)).to_be_visible(timeout=60000)
                page.get_by_role("button", name="Install local Qwen", exact=False).click(timeout=60000)
                expect(page.get_by_text("Local Qwen installed. Test scan:", exact=False)).to_be_visible(timeout=720000)
                print("Verified bundled llama.cpp, pinned Qwen weights, and first-install scan", flush=True)
                page.goto(base + "/documents", wait_until="domcontentloaded")
                page.get_by_role("button", name="Scan Unreviewed (1)", exact=True).click(timeout=30000)
                expect(page.locator("#terminal-content")).to_contain_text("Receipt Analysis complete", timeout=210000)
                browser.close()
            row, = json.loads((app_dir / "receipt_analyses_snapshot.json").read_text())["analyses"]
            assert (row["analysis_source"], row["analysis_model"], row["receipt_date"],
                    row["total_amount"], row["currency"]) == (
                "local", "Qwen3-VL-2B-Instruct", "2026-03-19", 18.50, "USD",
            ), row
            assert row["vendor"].casefold() == "sample market", row
            print("Native installed app read the expected synthetic receipt fields without an OpenAI key.")
        except Exception:
            for log in (root / "install.log", app_dir / "crash.log"):
                if log.is_file():
                    print(log.read_text(encoding="utf-8-sig", errors="replace")[-5000:])
            raise


if __name__ == "__main__":
    main()
