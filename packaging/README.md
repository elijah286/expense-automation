# Standalone desktop builds

These scripts produce a self-contained **Expense Automator** app (no separate Python install). The macOS `.app` opens an **embedded window** (pywebview on the main thread, not Safari) on port 8080 — one Dock icon and no separate browser chrome. Set `EXPENSE_AUTOMATOR_USE_BROWSER=1` to open the system browser instead. `EXPENSE_AUTOMATOR_NATIVE=1` selects NiceGUI’s multiprocessing webview (often duplicate Dock icons).

## Prerequisites (build machine only)

- Python 3.10+ with pip
- Same OS as the target: build macOS artifacts on a Mac, Windows artifacts on Windows
- ~1 GB free disk for Chromium + PyInstaller output

The shared PyInstaller spec fetches and verifies the platform-specific
[llama.cpp runtime](https://github.com/ggml-org/llama.cpp/releases/tag/b13171)
and bundles its archive with the app. **Install local Qwen** in Settings
unpacks that runtime and downloads and verifies the optional
[Qwen3-VL-2B-Instruct weights](https://huggingface.co/Qwen/Qwen3-VL-2B-Instruct-GGUF/tree/52d6c8ffea26cc873ac5ad116f8631268d7eb503)
in the user's app data directory. The regular installer does not include the
1.6 GB model download. No separate runtime or Python installation is required.

Icons (`.icns` / `.ico`) are generated automatically by the build scripts from `packaging/generate_icons.py`. To regenerate only the icons:

```bash
./.venv-build/bin/python packaging/generate_icons.py   # or any env with Pillow
```

## macOS

From the repository root:

```bash
./packaging/build_macos.sh
```

After a full build, you can **iterate on the DMG background only** (regenerates `dmg_background.png` and re-runs `create-dmg`; ~seconds instead of a full PyInstaller run):

```bash
./packaging/quick_redmg.sh
```

Outputs:

- `dist/Expense Automator.app` — drag to Applications (custom icon in the Dock / Finder)
- `dist/Expense.Automator.<VERSION>.dmg` — illustrated “drag to Applications” disk image (Firefox-style night scene + arrow; see `packaging/generate_dmg_background.py`)

`quick_redmg.sh` writes `dist/Expense Automator.dmg` for a quick local rebuild. Published releases include the stable asset name `Expense.Automator.dmg` alongside the versioned DMG.

Playwright’s Chromium bundle is copied into `Contents/Resources/ms-playwright` (it is not embedded by PyInstaller; nested browser `.app` bundles break codesign).

### DMG layout (create-dmg)

The script **requires [create-dmg](https://github.com/create-dmg/create-dmg)** for the custom Finder background. If Homebrew is available, the build runs `brew install create-dmg` automatically. Otherwise install it yourself: `brew install create-dmg`.

If you cannot use `create-dmg`, set **`ALLOW_PLAIN_DMG=1`** to build a minimal DMG with `hdiutil` only (no illustrated background).

### CI: rebuild on every push to `main`

GitHub Actions workflow **`.github/workflows/macos-dmg.yml`** runs `./packaging/build_macos.sh` on each push to `main` and uploads the versioned DMG as a workflow artifact (Actions → latest run → Artifacts).

First launch: macOS may show a security prompt for an unsigned app. Control-click → Open, or allow in **System Settings → Privacy & Security**.

## Windows

In PowerShell, from the repository root:

```powershell
.\packaging\build_windows.ps1
```

Outputs:

- `dist\ExpenseAutomator\` — folder containing `ExpenseAutomator.exe`, `ms-playwright\`, and dependencies (must be kept together)
- Run `iscc packaging\ExpenseAutomator.iss` (Inno Setup) to build `dist\ExpenseAutomator_Setup_<VERSION>.exe` if you install [Inno Setup](https://jrsoftware.org/isinfo.php)

Interactive setup offers one launch on the Finish page. The app prepares Chromium on first launch. Silent setup leaves launching to its caller, including the in-app updater. The Windows release check verifies that silent setup starts no app and that launching the executable twice keeps the first server running.

Published releases include the stable download filename `ExpenseAutomator_Setup.exe` alongside the versioned installer.

The **Release** workflow requires both macOS and Windows to pass local recovery tests and real Qwen inference before publishing either installer. Generated receipts exercise an itemized scan, header and payment crops, and recovery of one missing total while preserving other fields. The Windows job also tests setup and cancellation in a fresh install, then reuses that install's model. The macOS job installs verified weights in a temporary directory and gives inference more time on the hosted runner without changing the app's timeout. To check Windows ahead of a release without publishing, run `gh workflow run Release -f windows_smoke_only=true`.

To run the same checks from the project root with an installed model, use `python -m unittest discover -s tests -p "test_qwen_recovery.py"` and `python tests/qwen_regression.py --model-dir "$HOME/.expense-automator"`. On Windows, use `"$HOME\.expense-automator"` in PowerShell. Use `--install` instead of `--model-dir` for a fresh temporary download. The checks use synthetic inputs and require no OpenAI key.

Build the Windows artifacts **on a Windows machine** (PyInstaller targets the host OS). macOS cannot produce a Windows `.exe`.

## Data and config

- Settings and caches: `~/.expense-automator` (same as the Python-from-source workflow).
- First run of a frozen build creates `~/.expense-automator/.env` from the bundled `.env.example` if missing.

## Signing & notarization (optional)

For wide distribution on macOS, sign and notarize the `.app` with your Apple Developer ID. The scripts here do not automate that.

## Windows receipt verification

The Windows build script prepares the Latin-script weights from [Tesseract tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast/tree/87416418657359cb625c412a48b6e1d6d41c29bd) and checks the model and license against pinned SHA-256 digests. The model adds about 85 MiB before compression. PyInstaller includes the model, its Apache 2.0 license and source attribution. No separate OCR installation or runtime download is needed. The bundled HEIC decoder supports phone photos on both platforms.

For a Windows source checkout, run these commands from the project root after installing the requirements.

```powershell
python packaging/prepare_receipt_ocr.py
python -m unittest discover -s tests -p "test_receipt_reliability.py"
python -m unittest discover -s tests -p "test_receipt_audit.py"
python -m web --check-receipt-ocr
```

The Windows build runs the two regression suites and launches the packaged executable with `--check-receipt-ocr` before creating an installer. The executable must recover a date, amount and currency from a generated photo and a mixed PDF, plus the merchant from the PDF text layer. It exits before loading user settings or starting the web server. A missing dependency, missing language pack or incorrect reading fails the build. Source tests exercise both scan modes with stubbed providers. The release workflow also tests the installed local Qwen runtime.

The synthetic comparison in `tests/receipt_parity_benchmark.py` reports field accuracy, expected links in the first three candidates, wrong high-confidence links, duplicate payments and elapsed time. The four fixtures are smoke tests. For release decisions, validate a held-out set of trips with confirmed payment identities, known missing receipts, and different merchants from any receipts used to learn aliases. Compare a candidate local model with the current model on the same machine, including peak memory and manual corrections. Keep genuine receipts, generated reports and credentials out of the repository.
