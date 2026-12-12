"""Verify the production update on clean hosted runners using synthetic data."""
import hashlib
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen


ROOT = Path(os.environ["RUNNER_TEMP"]) / "ea-release-update-test"
DOWNLOAD = "https://github.com/elijah286/expense-automation/releases/download/v1.16.19/"
RELEASES = "https://api.github.com/repos/elijah286/expense-automation/releases?per_page=30"
WINDOWS = sys.platform == "win32"
SETTINGS_URL = "http://127.0.0.1:8587/settings"
APP_NAME = "Expense Automator.app"
STATE = Path.home() / ".expense-automator"


def previous_install(env):
    if WINDOWS:
        installer = ROOT / "previous.exe"
        asset = "ExpenseAutomator_Setup_1.16.19.exe"
        target = ROOT / "installed"
    else:
        installer = ROOT / "previous.dmg"
        asset = "Expense.Automator.1.16.19.dmg"
        target = ROOT / APP_NAME
    subprocess.run(
        ["curl", "-fsSL", "--retry", "4", "--max-time", "230", "-o", str(installer), DOWNLOAD + asset],
        check=True, timeout=420,
    )
    expected = (
        "4a8c69abe536f1eee2fb3da0a349fdf2e81660ecd7b9f850da28da2463025bbf" if WINDOWS else
        "7c46ea7fe55acdbcff1d4aafb6828b0d522f4d166a9652187a8be1cb7dd6f2f9"
    )
    with installer.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != expected:
            raise RuntimeError("The downloaded v1.16.19 installer failed its checksum check.")
    if WINDOWS:
        subprocess.run(
            [str(installer), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
             f"/DIR={target}", f"/LOG={ROOT / 'previous.log'}"],
            env=env, check=True, timeout=150,
        )
        return target / "ExpenseAutomator.exe"
    mount = ROOT / "mounted"
    mount.mkdir()
    subprocess.run(
        ["hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen", "-mountpoint", str(mount), str(installer)],
        check=True, timeout=100, stdout=subprocess.DEVNULL,
    )
    try:
        subprocess.run(["ditto", str(mount / APP_NAME), str(target)], check=True, timeout=100)
    finally:
        subprocess.run(["hdiutil", "detach", str(mount)], check=True, timeout=40)
    assert installed_version(target / "Contents/MacOS/ExpenseAutomator") == "1.16.19"
    executable = target / "Contents/MacOS/ExpenseAutomator"
    with (ROOT / "previous-app.log").open("w") as log:
        subprocess.Popen([str(executable)], env=env, stdout=log, stderr=log)
    return executable


def installed_version(exe):
    if WINDOWS:
        return (exe.parent / "_internal" / "VERSION").read_text().strip()
    return plistlib.loads((exe.parent.parent / "Info.plist").read_bytes())["CFBundleShortVersionString"]


def wait_for_upgrade(exe):
    deadline = time.monotonic() + 480
    attempted = False
    last_version = None
    while time.monotonic() < deadline:
        try:
            info = json.loads((STATE / "update_attempts.json").read_text())
            if not attempted and (info.get("from"), info.get("target")) == ("1.16.19", "1.16.20"):
                print("The installed client started updating from v1.16.19 to v1.16.20.", flush=True)
                attempted = True
        except (FileNotFoundError, json.JSONDecodeError, PermissionError):
            pass
        try:
            version = installed_version(exe)
            if version != last_version:
                print(f"Version installed on disk: {version}", flush=True)
                last_version = version
            if version == "1.16.19" and not attempted and time.monotonic() > deadline - 390:
                raise RuntimeError("Version 1.16.19 did not start a download within 90 seconds")
            if version == "1.16.20":
                with urlopen(SETTINGS_URL, timeout=3) as response:
                    active = response.status == 200
                install_log = STATE / "windows_install_inno.log"
                if active and (not WINDOWS or "Installation process succeeded." in install_log.read_text(errors="replace")):
                    assert attempted, "Did not observe v1.16.19 initiate the upgrade"
                    return
        except (URLError, TimeoutError, FileNotFoundError, PermissionError):
            pass
        time.sleep(1)
    raise RuntimeError("The v1.16.20 installer did not replace and relaunch the v1.16.19 app")


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true" or STATE.exists():
        raise RuntimeError("Run only on a clean GitHub Actions runner.")
    ROOT.mkdir()
    STATE.mkdir()
    marker = STATE / "synthetic-release-verification.txt"
    marker.write_text("preserve existing app data")
    env = dict(
        os.environ, EXPENSE_AUTOMATOR_USE_BROWSER="1", EXPENSE_AUTOMATOR_NATIVE="0",
        BROWSER="none", NICEGUI_PORT="8587", OPENAI_API_KEY="",
    )
    try:
        # Report the public API view from this hosted runner. The installed
        # client must still discover, download, install and relaunch itself.
        try:
            from urllib.request import Request
            request = Request(RELEASES, headers={"Accept": "application/vnd.github+json"})
            with urlopen(request, timeout=20) as response:
                releases = json.load(response)
                print("Public feed", response.status, "remaining requests",
                      response.headers.get("x-ratelimit-remaining"), flush=True)
                print("Published tags and asset counts",
                      [(r["tag_name"], len(r["assets"])) for r in releases[:3]], flush=True)
        except (TimeoutError, URLError) as exc:
            print("Public release check", type(exc).__name__, str(exc), flush=True)
            if hasattr(exc, "headers"):
                print("Remaining requests", exc.headers.get("x-ratelimit-remaining"),
                      "reset at", exc.headers.get("x-ratelimit-reset"), flush=True)
        executable = previous_install(env)
        wait_for_upgrade(executable)
        subprocess.run([str(executable), "--check-receipt-ocr"], env=env, check=True, timeout=130)
        assert marker.read_text() == "preserve existing app data"
        print(f"On {sys.platform}, v1.16.19 updated to v1.16.20 and relaunched. "
              "Packaged OCR passed and the data marker survived.")
    except Exception:
        for path in (
            STATE / "crash.log", STATE / "update_attempts.json", STATE / "windows_update.log",
            STATE / "windows_install_inno.log", ROOT / "previous.log", ROOT / "previous-app.log",
        ):
            if path.is_file():
                print(f"\n--- {path.name} ---\n{path.read_text(errors='replace')[-6500:]}")
        raise


if __name__ == "__main__":
    main()
