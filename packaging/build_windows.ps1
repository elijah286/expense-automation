# Build standalone Expense Automator on Windows (run from repo root in PowerShell)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$ver = python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
if ([version]$ver -lt [version]"3.10") {
    Write-Error "Python 3.10+ is required for this build. Found $ver"
}

$Venv = if ($env:VENV) { $env:VENV } else { Join-Path $Root ".venv-build" }
if (-not (Test-Path $Venv)) {
    python -m venv $Venv
}
$Activate = Join-Path $Venv "Scripts\Activate.ps1"
. $Activate

python -m pip install -q -U pip
python -m pip install -q -r requirements.txt -r requirements-build.txt

python (Join-Path $Root "packaging\generate_icons.py")
python (Join-Path $Root "packaging\prepare_receipt_ocr.py")
if ($LASTEXITCODE -ne 0) { throw "Failed to prepare the offline receipt OCR data" }

python -m unittest discover -s tests -p "test_windows_startup.py"
if ($LASTEXITCODE -ne 0) { throw "Windows startup checks failed" }
python -m unittest discover -s tests -p "test_receipt_orientation.py"
if ($LASTEXITCODE -ne 0) { throw "Receipt orientation failed on Windows" }
python -m unittest discover -s tests -p "test_receipt_date_roles.py"
if ($LASTEXITCODE -ne 0) { throw "Receipt date verification failed on Windows" }
python -m unittest discover -s tests -p "test_receipt_reliability.py"
if ($LASTEXITCODE -ne 0) { throw "Receipt verification failed on Windows" }
python -m unittest discover -s tests -p "test_receipt_second_pass.py"
if ($LASTEXITCODE -ne 0) { throw "Receipt evidence and local resource checks failed on Windows" }
python -m unittest discover -s tests -p "test_receipt_audit.py"
if ($LASTEXITCODE -ne 0) { throw "Receipt matching failed on Windows" }

# Chromium is downloaded on first launch (not bundled — saves ~500 MB).

if (Test-Path (Join-Path $Root "build")) { Remove-Item -Recurse -Force (Join-Path $Root "build") }
if (Test-Path (Join-Path $Root "dist")) { Remove-Item -Recurse -Force (Join-Path $Root "dist") }

pyinstaller (Join-Path $Root "packaging\expense_automator.spec") --noconfirm --clean

$Out = Join-Path $Root "dist\ExpenseAutomator\ExpenseAutomator.exe"
if (-not (Test-Path $Out)) {
    Write-Error "Expected $Out"
}

$Check = Start-Process -FilePath $Out -ArgumentList "--check-receipt-ocr" -PassThru -Wait
if ($Check.ExitCode -ne 0) { throw "Packaged receipt OCR check failed ($($Check.ExitCode))" }

Write-Host "Built: $Out"
Write-Host "Optional: install Inno Setup and run: iscc packaging\ExpenseAutomator.iss"
