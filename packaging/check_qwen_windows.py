import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import psutil
from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import Page, expect, sync_playwright


def _verify_qwen_setup(page: Page) -> None:
    warning = page.get_by_role("dialog", name="Local model: performance and battery")
    install = page.get_by_role("button", name="Install local Qwen", exact=False)
    progress = page.get_by_role("region", name="Background activity").filter(has_text="Qwen setup")
    success = page.get_by_text("Local Qwen installed. Test scan:", exact=False)
    failure = page.get_by_role("dialog").filter(has_text="Qwen setup")
    deadline = time.monotonic() + 720

    for attempt in range(2):
        outcome = success.or_(failure)
        install.click(timeout=60000)
        expect(warning.get_by_text("Setup may download", exact=False)).to_be_visible()
        warning.get_by_role("button", name="Continue with Qwen", exact=True).click()
        outcome.or_(progress).first.wait_for(state="attached", timeout=30000)
        outcome.first.wait_for(state="attached", timeout=max(1, (deadline - time.monotonic()) * 1000))
        if success.count():
            expect(success).to_be_visible()
            return
        message = failure.inner_text()
        # Acknowledge the same persistent diagnostic a desktop user sees.
        # Only the documented transient download error warrants a retry.
        failure.get_by_role("button", name="Close", exact=True).click()
        expect(failure).to_have_count(0)
        if attempt or "Could not download Qwen. Check your connection and try again." not in message:
            raise RuntimeError(message)
        print(f"{message} Retrying Qwen setup once.", flush=True)
        expect(progress).to_be_hidden()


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
        process = None
        try:
            subprocess.run(
                [str(installer), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                 f"/DIR={installed}", f"/LOG={root / 'install.log'}"],
                check=True, timeout=180, env=env,
            )
            exe = installed / "ExpenseAutomator.exe"
            assert exe.is_file(), "Installer did not lay down the native Windows executable"
            assert not list(installed.rglob("*.gguf")), "Model weights should not be bundled"
            assert not any(
                proc.info["exe"] and Path(proc.info["exe"]) == exe for proc in psutil.process_iter(["exe"])
            ), "Silent install launched the app before the updater could relaunch it"
            process = subprocess.Popen([str(exe)], env=env)
            for _ in range(90):
                if process.poll() is not None:
                    raise RuntimeError(f"The installed Windows app exited early ({process.returncode})")
                try:
                    with urlopen(base + "/api/desktop-ready", timeout=2) as response:
                        if json.load(response).get("app") == "expense-automator":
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
                expect(page.get_by_role("group", name="Local Qwen setup")).to_be_visible(timeout=60000)
                expect(page.locator(".ea-view-loading")).to_be_hidden()
                # A second launch must exit promptly and leave this server and form intact.
                subprocess.run([str(exe)], check=True, timeout=30, env=env)
                assert process.poll() is None, "A second launch stopped the running server"
                picker = page.get_by_role("dialog", name="Choose a receipt AI provider")
                proceed = picker.get_by_role("button", name="Continue with Qwen", exact=True)
                _verify_qwen_setup(page)
                print("Verified bundled llama.cpp, pinned Qwen weights, and first-install scan", flush=True)
                page.goto(base + "/documents", wait_until="domcontentloaded")
                scan = page.get_by_role("button", name="Scan Unreviewed (1)", exact=True)
                progress = page.get_by_role("region", name="Background activity")
                scan.click(timeout=30000)
                expect(picker.get_by_text("scan unreviewed receipts with Qwen", exact=False)).to_be_visible()
                proceed.click()
                expect(picker).to_have_count(0)
                for _ in range(100):
                    workers = [process for process in psutil.process_iter(["name", "exe"])
                               if process.info["name"] == "llama-mtmd-cli.exe" and process.info["exe"]
                               and app_dir in Path(process.info["exe"]).parents]
                    if workers:
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError("The installed Windows app did not start native inference")
                expect(progress).to_be_visible()
                progress.get_by_role("button", name="Cancel", exact=True).click()
                expect(progress).to_be_hidden(timeout=10000)
                assert not any(worker.is_running() for worker in workers), "Cancellation left inference running"
                assert not (app_dir / "receipt_analyses_snapshot.json").exists(), "Canceled scan was saved"
                print("Canceled native inference without leaving a process or partial receipt analysis.", flush=True)
                scan.click(timeout=30000)
                proceed.click()
                expect(page.locator("#terminal-content")).to_contain_text("Receipt Analysis complete", timeout=210000)
                browser.close()
            row, = json.loads((app_dir / "receipt_analyses_snapshot.json").read_text())["analyses"]
            assert (row["analysis_source"], row["analysis_model"], row["receipt_date"],
                    row["total_amount"], row["currency"]) == (
                "local", "Qwen3-VL-2B-Instruct", "2026-03-19", 18.50, "USD",
            ), row
            assert row["vendor"].casefold() == "sample market", row
            print("Native installed app read the expected synthetic receipt fields without an OpenAI key.")
            # Reuse the isolated install's verified weights and native CLI.
            subprocess.run(
                [sys.executable, str(project / "tests" / "qwen_regression.py"), "--model-dir", str(app_dir)],
                check=True, env=env, timeout=900,
            )
        except Exception:
            for log in (root / "install.log", app_dir / "crash.log",
                        *sorted((app_dir / "automation-logs").glob("*.log"))):
                if log.is_file():
                    print(f"\n--- {log.name} ---\n{log.read_text(encoding='utf-8-sig', errors='replace')[-5000:]}")
            raise
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


if __name__ == "__main__":
    main()
