# Expense Automator

Automates expense-report entry by driving a real browser against the legacy expense portal. Instead of tedious copy-paste, the tool scrapes your credit-card transactions, matches them to receipt photos, and fills everything in for you.

## Download

| Platform | Installer |
|----------|-----------|
| **macOS** | [Expense Automator.dmg](https://github.com/elijah286/expense-automation/releases/latest/download/Expense.Automator.dmg) |
| **Windows** | [ExpenseAutomator_Setup.exe](https://github.com/elijah286/expense-automation/releases/latest/download/ExpenseAutomator_Setup.exe) |

Watch the Expense Automator walkthrough on the [download page](https://expense-automation-production-d3f7.up.railway.app/).

---

### How it works & what it does with your data

Both scan modes first apply camera orientation and check the direction of the printed text on your device. Thumbnails and previews use the same rotation as the scan. The original attachment stays unchanged. If a date is missing or suspect, the scanner can recheck sharpened views locally and ask the selected provider to reread cropped portions. In OpenAI mode this can incur an additional API charge. Local mode keeps all processing on your device. Rescan older photos to refresh their orientation and extracted fields. The installers include [PaddlePaddle's document orientation classifier](https://huggingface.co/PaddlePaddle/PP-LCNet_x1_0_doc_ori_onnx) under Apache 2.0. A compact index of city and region names derived from [GeoNames](https://www.geonames.org/) ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)) helps validate seller locations offline.

This app does **exactly what you would do by hand** — it opens a real browser window, logs into Oracle with your credentials, reads your credit-card transactions, and types values into the expense-report form. You can watch every step happen live on screen.

- **Passwords are stored in your system keychain** (macOS Keychain / Windows Credential Manager) — the same secure vault your OS uses for Wi-Fi passwords and website logins. They are **never** written to plain-text files, logs, or sent anywhere other than the Oracle login page itself.
- **The app keeps its own data on your machine.** Expense Automator has no central service that collects or stores your organization's private data. It connects to your organization's Oracle portal to work with expense reports. Oracle import and on-device receipt processing do not send data to a cloud AI. In OpenAI mode, scans send full images and PDFs, or a PDF made from readable HTML receipt text. Matching and categorization send extracted receipt and transaction fields and, for categorization, Oracle's available expense types. The app also checks GitHub for software updates.
- **The code is open-source** — you (or anyone you trust) can audit what leaves your device.

**Optional usage reporting** is off by default. If a private collector is configured,
**Settings > Usage reporting** lets you opt in. Just before starting a new Oracle
report, the app sends only the estimated minutes that report could save and
whether this is the first report shared from this installation. It does not send
account, device, report, or transaction identifiers, receipts, amounts, or Oracle
details. The collector stores only running totals, not individual requests.
The public Railway website is not used for these requests because its edge logs
source IPs. The website can display rounded totals once at least ten opted-in
installations have reported, then updates them in batches. It does not publish
individual reports or count unique people.

Click **Expense Automator** in the top-left corner of the app to open About for privacy and scan-cost details, feedback and contribution links, and access to **Software Update**. On macOS, **Expense Automator > About Expense Automator** opens the same dialog. Its **Download Expense Automator** link opens the [download site](https://expense-automation-production-d3f7.up.railway.app/), which has its own About dialog. This independent project is not officially supported or maintained by your organization and is provided as is, without warranty. Use it at your own risk and follow your organization's policies.

**AI costs:** The app is free. With the default GPT-4.1 mini model, scanning one 1024 x 1024 receipt photo with roughly 1,000 prompt tokens and 500 response tokens costs about $0.002 USD (about $0.20 for 100 similar scans). This estimate excludes AI matching and rescans. Larger images, multi-page PDFs, and other models can change the cost. See [OpenAI API pricing](https://openai.com/api/pricing/) and [your actual usage](https://platform.openai.com/usage).

## Feedback and contributions

Have an idea or a question? [Say hello in GitHub Discussions](https://github.com/elijah286/expense-automation/discussions), or [report a bug in Issues](https://github.com/elijah286/expense-automation/issues/new/choose). GitHub posts are public, so use fictional examples and keep receipts, expense details, internal URLs, and credentials out of posts and attachments.

To work on the code or docs, start with the [contributor guide](CONTRIBUTING.md). In the app, **About > Want to contribute code? > Copy IDE prompt** gives your IDE's coding assistant instructions to fork the repo, clone it, and prepare a pull request.

---

## Dashboard

Once setup is complete, the dashboard shows your open card transactions,
receipt files, and matches to review across active reports and unassigned
transactions. Drop photos, PDFs, or HTML receipts on the dashboard or choose files to add
them to Documents. If you already have receipts, run **Auto-Match** to check
them before treating unmatched transactions as missing receipts. Charges
you explicitly mark as receipt missing are excluded from the receipt-gap count.

**Personal impact** estimates time saved this month and all time on this
device. The pilot adds **5 estimated minutes per assisted card transaction**
and **20 estimated minutes of overhead per submitted report** with at least
one assisted transaction. A transaction counts once when you mark its report
as submitted, if the app matched the receipt and confirmed that it filled the
expense details in Oracle. Uploads and manually matched lines do not earn
credit, and resubmitting a report does not count it twice. The estimate uses
recorded automation and local History, not measured time. The optional shared
estimate is separate: it uses the same rates for eligible lines about to be
filled and is counted at report start, not after a successful submission. It
counts reporting installations (local app data directories), not unique people.
To avoid sending identifiers, the app does not retry a report's usage update;
an offline or unconfirmed request can be missed without interrupting submission.

## Expense types and descriptions

Both scan modes first check searchable PDFs and saved HTML on the device.
The reader looks for a seller, purchase or payment date, currency and amounts
that agree across an itemized receipt, payment confirmation or paid statement.
For example, a statement with a zero balance can still show a dated payment
that covers the charges. If the reader cannot verify the document, the
selected scanner handles it. When a seller name is unclear, the reader can
check a printed provider name against the host of a link in the PDF. It
never opens the link. It can also fill a missing ride provider on a new or
previously scanned PDF when the fare, printed domain, and rider and support
links agree. It leaves manual seller edits unchanged.

For French invoices issued on a supplier's behalf, the reader can use the
transaction date and euro amounts in the item table when the issuer and
supplier repeat in the footer. It checks each VAT rate, the net subtotal,
and the amount due. The issuer is a billing-name clue. The amount due alone
does not establish a separate card payment.

For a dated payment, the reader reconciles the receipt total with item prices
and card payments. A currency symbol can agree with a printed currency code.
If only a symbol is available, a seller address or two service locations
in the same country can support a currency inference. Inferred currencies
are flagged for review.

**Matching** checks abbreviated billing names against printed sellers, amounts,
currencies and dates. Multiple payments on the same card and day can match
a single combined posting or their separate charges. A separate charge takes
precedence when its seller and payment details agree. When different sellers
fit the same abbreviation equally well, check the originals in **Matching**.

Verified items can supply descriptions and Oracle expense types directly.
A room rate that includes breakfast counts as lodging. A separately purchased
inflight Wi-Fi pass uses a configured Wi-Fi or internet type, with Miscellaneous
Travel as a fallback. The selected model helps when the evidence is less clear.

### Vendor memory

**Settings > Vendor memory > Manage vendor memory** shows the purchases behind
each vendor's suggestions. Search for a vendor, then select **Review** to see
up to 100 recent purchases with dates, amounts, purchase types and sources.
The percentage is the share of purchases in the most frequent category.
An earlier vendor type from the old list has no purchase count.

- **Matching** learns from itemized receipts, completed reports and corrections
  saved in **Match details**. Approving a link confirms the receipt only. A
  model guess is never promoted to a correction. Hover over an expense type or
  open **Match details** to see why it was suggested.
- For a charge without a receipt, consistent evidence can suggest a category.
  A recurring inflight charge can suggest “Likely inflight Wi-Fi” when an
  approved Wi-Fi receipt has the same billing pattern, amount and currency.
  A vendor with several purchase types, such as a hotel with a restaurant,
  can remain unclassified until you choose a type. Price alone never decides.
- A **Default expense type** applies to unlinked charges. Clear it and select
  **Save default** to resume automatic suggestions. A transaction edit takes
  priority. **Correct** changes one purchase in memory without editing the
  original report. **Forget vendor** excludes existing evidence even after a
  rebuild. Future purchases can teach the app again.
- **Rebuild memory** refreshes the local index from available scans, transaction
  edits and saved reports. Your corrections and defaults survive report cleanup.
  Local Qwen can receive up to six summaries of relevant purchases, including
  same-currency price ranges. The app keeps this history out of cloud requests.
  It never attaches a historical receipt to a new charge based on vendor memory.
  Factory Reset clears memory along with other app data.

### Oracle expense types and justifications

Enter the exact dropdown labels, one per line, in **Settings > Oracle expense
types**. Report runs also read the current options from Oracle. No generic
category list substitutes for your portal's options.

**Matching** automatically suggests a receipt-based description under 300
characters when the receipt has enough detail, such as "Dinner with 3 entrees
in Munich". The model can include a printed city or county and venue when
useful. You can review or edit the description in **Match details**. The app
uses it for Oracle's Justification and falls back to the expense type label when
no description is available. Both OpenAI and local Qwen support descriptions.
If an older OpenAI scan lacks the needed detail, rescan that receipt in
**Documents** and rerun matching.

## Submission history

After submitting a named local report in Oracle, select it on **Submit** and
choose **Mark Report as Submitted**.
This saves a permanent, read-only snapshot in **History**, including the report's
expenses, classifications, matching data, automation results, and independent
copies of attached receipts. Cash and mileage entries confirmed by automation
are included; unsubmitted local drafts are not.

- Search the submissions table by report name, submission date, expense, or receipt.
- Open a report to search its expenses and extracted receipt metadata, view expense
  details, and open receipt images (with zoom), full multi-page PDFs, or HTML receipt text.
- History remains unchanged if you edit, restore, or delete active reports or
  original receipts. Restoring and re-submitting a report creates another snapshot.
- Archived receipts stay out of **Documents**, scans, and matching after cleanup.
  To reuse one, re-import it with **Documents → Add Files**, or **Restore** the
  report in Settings within five days. Select **Keep receipt documents** when
  archiving to leave originals available. History always keeps its own copies.
- Reports still in the old restore window are recovered automatically before
  cleanup. Previously purged reports cannot be recovered; missing receipts in
  recovered reports are flagged explicitly.

History is stored locally under `~/.expense-automator/submission_history/` with no
automatic expiry. Include this folder in your backups. **Reset to Defaults**
deletes History along with all other app data.

---

## Quick Start — get the app running in ~5 minutes

### Prerequisites

You need two things installed before you begin:

| What | Why | How to install |
|------|-----|----------------|
| **Python 3.10+** | Runs the app | See Step 0 below |
| **Git** | Downloads the code | See Step 0 below |

### Step 0: Install Python and Git (skip if you already have them)

<details>
<summary><strong>Mac</strong></summary>

1. Open the **Terminal** app (press `Cmd + Space`, type `Terminal`, hit Enter).
2. Paste this line and press Enter — it installs Homebrew, a tool manager for Mac:
   ```bash
   /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
   ```
   Follow any on-screen prompts (you may need to type your password).
3. Once Homebrew is installed, paste these two lines and press Enter:
   ```bash
   brew install python@3.12 git
   ```
4. Verify both are installed:
   ```bash
   python3 --version
   git --version
   ```
   You should see version numbers printed (e.g. `Python 3.12.x` and `git version 2.x.x`).

</details>

<details>
<summary><strong>Windows</strong></summary>

1. **Install Python**: go to https://www.python.org/downloads/ and click the big yellow **Download Python 3.12** button. Run the installer and **check the box "Add python.exe to PATH"** before clicking Install Now.
2. **Install Git**: go to https://git-scm.com/download/win and download the installer. Run it and accept all defaults.
3. Open **PowerShell** (press the Windows key, type `PowerShell`, hit Enter).
4. Verify both are installed:
   ```powershell
   python --version
   git --version
   ```
   You should see version numbers printed.

</details>

---

### Step 1: Download the code

Open a terminal (Mac: **Terminal**, Windows: **PowerShell**) and run:

```bash
git clone https://github.com/elijah286/expense-automation.git
cd expense-automation
```

---

### Step 2: Install dependencies

Copy and paste the commands for your OS. This creates an isolated environment and installs everything the app needs:

<details>
<summary><strong>Mac</strong></summary>

```bash
python3 -m venv .venv-rpa
source .venv-rpa/bin/activate
pip install -r requirements.txt
python packaging/prepare_receipt_ocr.py --orientation-only
python -m playwright install chromium
```

</details>

<details>
<summary><strong>Windows (PowerShell)</strong></summary>

```powershell
python -m venv .venv-rpa
.venv-rpa\Scripts\Activate.ps1
pip install -r requirements.txt
python packaging/prepare_receipt_ocr.py
python -m playwright install chromium
```

> If you get an error about "execution policies", run this first and try again:
> ```powershell
> Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
> ```

</details>

You will know it worked when you see `(.venv-rpa)` at the beginning of your terminal prompt.

---

### Step 3: Launch the app

Make sure you still see `(.venv-rpa)` in your terminal. If you don't, re-activate the environment first (see Step 2). Then run:

```bash
python -m web
```

When you run from source (`python -m web`), the UI opens in your **default browser** by default. On the **macOS `.app` build**, the UI opens in an **embedded window** (not Safari): one Dock icon and the window is driven by the app’s main thread so Activity Monitor should stay responsive. To use Safari with the installed app instead, set `EXPENSE_AUTOMATOR_USE_BROWSER=1`. For an alternate embedded mode from source, set `EXPENSE_AUTOMATOR_EMBEDDED=1`. `EXPENSE_AUTOMATOR_NATIVE=1` uses NiceGUI’s built-in pywebview path (an extra process and often duplicate Dock icons).

The launch screen shows what the app is doing, including update checks and first-time browser setup. When the size of an update is known, the progress bar shows the download percentage.

Use the theme switcher in the header to choose **Light**, **Dark**, or **System**. Your choice carries across views.

When switching views, supported browsers keep the current view visible until the next is ready. If a switch takes longer or the browser does not support this, the app shows which view is opening instead.

On macOS, if you previously enabled secure storage, the app asks before trying to read your saved Oracle sign-in or AI provider keys at launch. After you choose **Continue**, macOS may ask for your “login” Keychain password, which is usually your Mac sign-in password. Enter it only in the macOS dialog, never in Expense Automator. Choose **Not now** to continue without Keychain access, or use **Enable secure storage** in Settings when you're ready.

**On first launch, connect Oracle in Settings** — enter your Oracle portal URL and approver display name. You don't need an API key or a local model to open the workspace, import transactions, or organize documents. Under **Receipt AI**, set up either provider, both, or neither. Each Settings card saves independently.

- **Local Qwen** uses Qwen3-VL-2B-Instruct to read photos, PDFs, and HTML receipts and review possible matches. Receipt AI processing stays on your device, with no API key or per-token charges. **Install local Qwen** downloads about 1.6 GB of verified model weights and scans a built-in sample receipt. The desktop installer includes the runtime; you don't need Ollama or Python. For the full local workflow on supported 64-bit Macs and Windows PCs, have **at least 16 GB of RAM and 5 GB of free disk space** for the app, browser, and model together. The model installer's lower checks only cover installing and testing Qwen. Apple Silicon uses Metal. CPU-only processing can take longer, and large batches may slow other apps and drain the battery faster. Plug in laptops, start with a small batch, and verify fields and matches. If you already used the OCR beta, install Qwen to scan new receipts.
- **OpenAI** is preselected for new users and defaults to `gpt-4.1-mini`. It uses less of your computer's resources but needs internet and an [OpenAI API key](https://platform.openai.com/api-keys). Speed depends on your connection and the service; API charges vary by model and token usage. Scans send full images and PDFs, or a PDF made from readable HTML receipt text. Matching and categorization send extracted fields and, where needed, Oracle expense types. **Do not send confidential purchase information or data your organization hasn't approved for sharing.** For more detail, choose **What is sent to AI?** in Settings.

Before a scan, rescan, or match, choose a provider and review what it will do. **Continue** uses that provider for this run only. Select **Do not ask again** before continuing to make it the default and skip future prompts. You can still select **Change** next to a run action, or turn **Ask me every time** back on in **Receipt AI** settings. Changing the default in Settings turns the prompt back on unless you explicitly switch it off again. If a provider isn't ready, the app offers setup or lets you choose the other provider; it never switches on its own.

To replace an OpenAI key, click **Replace OpenAI API key**. **Cancel** keeps the current key. **Clear saved key** removes it from this app immediately and cannot be undone; it does not revoke the key in OpenAI. Enter the new key and click **Save Receipt AI Settings**.

If Qwen runs out of memory or disk space, a message stays open until you dismiss it. It explains the limit and how to retry. Previously saved scans are kept. Close memory-intensive apps or free up disk space as directed, then retry the unfinished documents. If the computer stops Qwen without reporting why, the app flags the uncertainty.

If Qwen starts repeating text or its response cuts off, the app stops the scan for that page and retries once on this device. It keeps complete fields and asks only for the missing ones. A full scan can also recheck a blank seller, date, total or currency. If no usable fields came through, the shorter retry skips the item list.

Successful retries appear in **Activity** and the saved run log without opening a dialog. Check **Documents** for missing items or uncertain payment details. Failed scans and resource problems still open a dialog. Cropping blank margins or splitting a long receipt can help.

When **Auto-Match** rechecks a receipt header or payment section, Qwen reads the seller, date, location, payment details and any cancellation status. These checks leave the saved item list unchanged. Use **Rescan** in **Documents** to refresh the items.

Changing providers keeps existing receipt analyses and matches. To reprocess receipts, select them in **Documents** and choose **Rescan**. If there are no unreviewed receipts or interrupted rescans, **Scan Unreviewed** offers to rescan the available reviewed receipts in the current view. Missing originals can be re-imported separately.

An activity banner stays at the top while Expense Automator scrapes transactions, scans or matches receipts, prepares a submission in Oracle, or sets up local Qwen. It shows the current step and a percentage when progress can be measured. You can keep using the app; **View activity** returns to the active page or item with **Activity** expanded. **Cancel** requests a stop. The banner stays visible until the operation ends, then switches to any work still running. Completed scans are kept.

Open **Activity** at the bottom of any page to see recent updates. It follows your light or dark theme and scrolls to new updates unless you scroll back to read older ones. Choose **Latest updates** to resume following. Open **Technical details** under an error to see the full message. **Copy log** and the copy button on each row include collapsed details, so check for private information before sharing. **Clear view** empties the panel without deleting saved run logs.

After cancelling a receipt rescan, use **Resume Rescan** in **Documents** to finish the interrupted rescans in the current view. Previous results are kept until each receipt is successfully rescanned. Receipts that have never been scanned are still picked up by **Scan Unreviewed**.

For receipt scans and rescans, **Activity** lists each file's extracted merchant, purchase date, and total with currency when available. Click a scan result (including **Review Required** results) to open that receipt's preview in **Documents**. The panel stays open so you can review other results. It flags missing fields and summarizes how many files were scanned and how many need review. The saved local run log includes these details, so check it before sharing.

Oracle username and password are optional: save them to your local system keychain to sign in automatically for transaction scraping and report submission. Enable **Secure storage** first if prompted, then click **Save Oracle Settings** in the Oracle card. Oracle credentials are never saved in a plain-text settings file; a keychain failure is reported rather than falling back to a file.

Saved sign-in is tried **once per browser launch**, only on the saved HTTPS portal origin. Redirected SSO on a different origin, unsupported login forms, and MFA still require you to sign in in Chromium; automation continues once the Oracle session is detected. No stored sign-in is required to use the workflow.

After **Scrape Transactions**, the Transactions page shows when Chromium is opening, when Oracle is waiting for sign-in, and when the scrape is running. Chromium can take a minute to appear. The app tries to open it at the side of your display. If the window is hidden, choose **Show Chromium** while the app waits for sign-in, or select Chrome or Chromium in the Dock or taskbar. Finish sign-in and any two-factor prompt there; the scrape resumes automatically.

If Chromium opens but the Oracle page does not load, Expense Automator retries opening the portal before attempting sign-in. If it still cannot load, check your VPN and the portal URL in Settings, then choose **Try Again** in the recovery prompt.

If transaction scraping or report preparation hits an Oracle error, Expense Automator opens **Activity** and pauses. Review the error, make the correction in Chromium, and choose **Try Again** to continue in the same browser or **Cancel Operation** to stop. If the approver name is wrong, select the correct approver in Chromium or save the exact Oracle display name in **Settings** before retrying. A cancelled report is not submitted; any Oracle draft changes already saved remain in Oracle.

If Oracle rejects the saved login, reports an expired password, or locks the account, the app notifies you and pauses automatic sign-in across launches to avoid repeated bad-password attempts. You can finish signing in manually for the current run. After corporate password rotation, enter the current password in **Settings** and save to re-enable automatic login. A blank password keeps the existing one for the same account and portal; changing either requires a new password. **Forget saved sign-in** removes the Oracle credentials without affecting your API key. Factory reset removes both.

> **Every time you come back later**, open a terminal, `cd` into the project folder, activate the environment, and run `python -m web`:
>
> Mac:
> ```bash
> cd expense-automation
> source .venv-rpa/bin/activate
> python -m web
> ```
>
> Windows:
> ```powershell
> cd expense-automation
> .venv-rpa\Scripts\Activate.ps1
> python -m web
> ```

---

## How to use the app

Once you've entered your credentials, the Dashboard unlocks and the workflow is:

1. **Scrape transactions** — the app pulls your credit-card lines from Oracle.
2. **Import & analyze receipts** — add photos, PDFs, or HTML documents so the app can read amounts and dates.
   Both scan modes use the same original-document checks after transcription. They recover labeled seller details, purchase dates, totals, and card charges from HTML receipts and searchable PDFs. They also check photos and image-only PDF pages on the device using macOS Vision or the bundled Windows Tesseract Latin-script model. Windows setup downloads and verifies the language data once. The scanner never downloads OCR data. Other scripts still rely on the selected vision model on Windows. This check makes no additional cloud requests. If the total, currency, or card payment evidence conflicts, **Documents** shows what needs review and matching does not use that payment evidence. Missing optional details stay blank.
   Both models save purchased items separately from card payments. The Documents panel shows quantities, unit prices and line totals when available. Qwen requests up to 16 items per page. The app keeps up to 100 items per document. Older scans keep their original fields until rescanned.
   If an itemized hotel bill has no verified payment date, checkout can suggest a date for review, but it does not verify when the card was charged. On parking receipts, the scanner can reread a printed payment or exit timestamp separately from the entry time.
   All receipt types share the same Gregorian date reader. It recognizes purchase, payment, invoice and ride headings in 32 languages and reads local month names, weekdays, digits and times. For dates such as 03/04/2025, a printed format, seller locale, weekday or another agreeing date can clarify the order. The heading language alone cannot resolve it. A printed purchase or payment date takes priority. If only an invoice date, ride date or general date is available, **Documents** can show it as a suggestion. Check when you paid before choosing **Confirm date** in the preview. Previously scanned searchable PDFs and HTML receipts with missing dates can show recovered dates without rescanning.
   When a receipt shows a month and day without a year, **Documents** can suggest the year from a nearby original capture date or a dated screenshot filename. It labels the estimate and keeps the month and day visible even when the year is unknown. A photo date can also help distinguish two possible readings of a numeric date when one agrees exactly. Check the explanation in the preview, then select **Confirm date** or edit the field. These suggestions stay below the high-confidence threshold. Items marked canceled require manual linking. Check whether the card was charged before attaching one.

   You can also drop exported **.eml** messages. The app uses supported attachments first and removes identical copies within each message. Otherwise it creates a text-only PDF from the body on this device. It never loads remote images. Check the resulting document before scanning, particularly for forwarded messages. Body text can include personal details. With OpenAI selected, the resulting documents are sent to OpenAI for scanning. Choose Local model to keep scanning on this device. The imported document is also the file available for attachment to an expense report.
   **Documents** shows the shared receipt library for all reports. Originals no longer at their saved paths are marked **Unavailable**. Removing selected documents discards their extracted data and unfinished scans. Choose whether to keep or permanently delete their files; **History** is not deleted. Removing deleted or unavailable documents also clears their stale matches. Re-imports start **Not reviewed**, even with the same filename.
3. **Match & review** — the rule-based pass checks merchant, date, and an amount stated in the same currency. It recognizes billing-name variants when the amount closely agrees, and remembers aliases from approved matches, including archived reports. **Auto-Match** and **Rescan selected** offer to scan unreviewed documents first; otherwise they use only existing scans. **Not scanned** means the transaction hasn't been checked. On the Matching page, **Unmatched** means there is no linked receipt or scored suggestion to display. **No Receipt Link** also includes transactions with suggestions. Use **Choose receipt** to attach one manually. The selected model also categorizes the charge after matching. Cloud matching sends extracted fields and temporary candidate IDs, not receipt files or paths; Qwen keeps both on your device. A guessed exchange rate does not establish a match. Unapprove a match first if you want to reconsider its receipt.
   **Approve** on selected rows accepts the receipt shown for each row, linking the displayed suggestion if needed. Rows without an available receipt or with an unresolved payment assignment are skipped and reported. Review suggestions before selecting them. In **Match details**, change **Expense type** or **Description** and click **Save details**. These edits stay with the transaction through rematching and carry through to Oracle, including for transactions marked **Receipt Missing**.

   **Generate description** drafts text for one linked transaction, including a manual match, even when automatic descriptions are off. Local Qwen can read text across the linked receipt's pages on your device, even before the receipt has been scanned. OpenAI still receives only the transaction and extracted fields, not the original. Review or edit the draft and select **Save details** to keep it. Generating a draft leaves the receipt, approval and expense type unchanged.

   A **Manual** badge identifies your choice. The picker flags receipts already linked elsewhere. Confirm reuse only when the document covers separate payments. A folio with two equal card payments that add up to its total can appear for review even if the hotel and its billing operator have different names. If Oracle provides a separate billed amount and currency, a close receipt total in that currency can support a suggestion when the seller and date also agree. The app never guesses a conversion rate.
   Matching recognizes Square and Toast card descriptors even when Oracle omits the asterisk. Pixel-identical photos count as one when the matching evidence agrees, even if scans describe the merchant or line items differently or report the amount before versus after an itemized tip. Scans with conflicting evidence stay separate. If multiple originals qualify for one transaction, matching links the highest-confidence receipt. Ties use a consistent file order. You can switch originals with **Choose receipt** before accepting. No files are removed. **Rescan selected** reports the total checked, rule-based links, transactions scored by the model, and transactions with no qualifying receipt candidates.
   Matching considers competing card lines together. A tip and a base amount that reconcile to two card lines can appear for review. Only explicit, reconciled payment labels can produce separate links automatically. When two card lines have equally strong claims on the same payment, choose the receipt manually. When the seller has a different billing name, the model can compare just the names. The app checks that a suggested brand word occurs in both names and keeps the resulting suggestion below the bulk acceptance threshold. Rejecting a match suppresses that pairing on future runs while the evidence stays the same. Use **Undo rejections** to reconsider a line. Confidence scores rank evidence and have no statistical calibration.

   When a photo has no purchase date, matching can use its original camera date from **Taken**. A photo taken on the transaction date or up to three days afterward can help rank candidates for review but can never replace a printed purchase date or authorize an attachment. The app does not use file creation or import dates for matching. Both matching modes can check original searchable PDFs or use on-device text recognition to recover printed purchase dates and final totals with a tip, without sending the original for matching.

   A descriptive filename with a full date can support a missing seller or purchase date when the card details and printed total agree. It does not override printed evidence or establish the amount or currency. Matching flags these suggestions for confirmation.
   A bare dollar sign alone cannot identify a currency. The scanner can suggest a currency using a corroborated seller location, including a named airport. Check inferred currencies, uncertain transcribed dates and totals recovered from printed tip arithmetic before accepting. These matches stay below the high-confidence threshold. Recovered report history is excluded from learning merchant aliases.

   **Two equal card payments on one bill.** Select both transactions in **Matching** and choose **Rescan**. The app checks for two printed payments on the same card and date, reconciles each day's charges and taxes, and checks the bill total. When exactly two transactions agree on the billing name, date, currency, amount and expense category, the receipt can appear on both rows at **Low** confidence even if the seller uses a different name. Check both charges and approve them in Matching before submitting. A competing receipt or an extra identical charge keeps the split in review.

   Both providers can score near misses with supporting merchant spelling, purchase date, amount, or store location. The Matching table shows the linked receipt or the leading suggestion with a thumbnail and a percentage in the Match column. The green check marks an **approved receipt match**; scan status is shown in **Match details** and **Documents**. Scores below 60% are Low, 60–84% are Medium, and 85% or higher are High. **Match details** identifies suggestions that still need linking. **Accept All High** only accepts linked receipts. Select the transaction to see each suggested photo or PDF inline in **Match details**, along with the fields that agree. Select a preview to open the full receipt. **Choose receipt** lists the suggestions first. Scores combine evidence from the total, timing and seller with model support. The percentages rank evidence for review. Local matching re-checks up to six promising originals per unmatched transaction. On long receipts it looks more closely at the seller header or payment section. An automatic link still requires corroborated merchant, date, and charge, with no unresolved competition. The Auto-Match run log distinguishes re-read originals, shortlists sent to Qwen, and links made.
   **Run Auto-Match** or **Rescan** generates an expense type from your Oracle options and, when enabled, a rich description for the leading suggestion. These details describe the proposed receipt. Choosing that same receipt keeps them. Choosing another receipt discards them. Run matching again to fill these fields on older suggestions.
   Both scanners distinguish the final total, pre-tip amount, and clearly labeled card payments. One receipt can link to multiple transactions when it states separate payments with distinct amounts in its currency that reconcile to the total (for example, a ride and separately charged tip). Each payment can be used once; a subtotal or itemized tip alone does not establish a separate charge. Rescan older documents to extract these details. Ambiguous splits stay in review.
   Local matching can also verify a billing descriptor split across the printed seller and outlet lines, including receipts with dates like `19 Nov '26`. It still requires a matching charge and an independently readable purchase date. A run that makes no new links reports how many existing links it kept.
   On-device scans keep separately printed card payments even when they use the receipt's currency. They use searchable PDF text or on-device photo text recognition to check printed purchase dates and explicit card payments. A numbered reprint marker after a purchase timestamp does not hide an otherwise clear date. Dates with a written month or an unambiguous numeric format can be read regardless of currency. When numbers alone are ambiguous, the app looks for a printed date format, an agreeing purchase date, or a reliable seller locale. Mexican seller RFC and address details can help identify the locale. The app never uses currency, device locale, or the transaction date to decide date order. If the evidence still conflicts, the full date stays blank for review.
   OpenAI copies the date as printed; the app normalizes it and checks the original locally when text recognition is available. A transaction timestamp such as `TransactionDate: 06/APR/2026 09:43:33 (IST)` uses the printed calendar day, not the receipt-generation date. Rescan any receipts with missing or incorrect dates saved by older versions.
   The current date rules out future purchase dates, with one day of leeway for time zones. It does not override a printed format or seller locale, or favor a recent date over a valid historical one.
   If a total is marked only with `$`, the local scan keeps that symbol. A printed seller address or country can confirm a single local currency that uses `$`, such as USD, CAD, or AUD. A stated currency code takes precedence. If the symbol cannot be resolved, **Documents** shows the amount with `$` but leaves its currency unconfirmed for matching.
   Local matching can break an otherwise equal tie using a printed seller city plus region or country when Oracle includes those merchant fields. It can also corroborate explicitly supplied Oracle merchant coordinates with a photo taken near the merchant on the printed purchase day. Location never replaces merchant, date, or charge evidence. GPS is read only for local ties and is not saved to receipt scans or passed to a model. Review location-assisted matches before accepting them.
   If Auto-Match reports an overlap with **History**, check Oracle before matching or submitting those charges again. The notice compares merchant, date, currency and amount; it does not reuse archived receipts or mark charges submitted.
4. **Prepare the report in Oracle** — choose **All (no filter)** for all card transactions, **Uncategorized** for unassigned ones, or a named report to limit the selection. You don't need a local report. The app saves the draft without changing local assignments. It never clicks **Submit**; review and submit the report yourself in Oracle. If Oracle confirms submission while the app is finishing the report, the app recognizes it instead of trying to save again. For a named report, choose **Mark as Submitted** when prompted to preserve it in app History.
   New drafts use `Report name - YYYY-MM-DD` as their Oracle Purpose. The app caps new Purposes at 30 characters (or less if Oracle's field has a smaller limit), shortening the title while keeping the date. For **All (no filter)** or **Uncategorized**, set **Oracle report name** on **Submit**; a named local report uses its saved name without changing it in the app. Resuming a draft keeps its existing Purpose. To rename an older draft, edit its Purpose in Oracle before submitting it.
   Running **All (no filter)** or **Uncategorized** again reopens the last draft when the selection still includes its card charges, even if you've added new ones. If Oracle confirms that the report was submitted, the app starts a new draft for available charges. When the report list shows a shortened Purpose, the app checks the full Purpose in the wizard and skips an unrelated draft without saving it.
   If the app cannot verify a unique match, **Choose an Oracle draft** lists the editable drafts Oracle shows on **Expenses Home**, including Purpose, status, date, and total when available. Choose the draft you recognize and click **Reopen selected draft**. No report is changed while you decide. If you already know the number, enter it under **Reopen a specific Oracle draft** on **Submit**, including when resuming an incomplete run. To leave old drafts untouched and prepare a separate one, choose **Start a new Oracle draft**. For an incomplete run, first use **Discard & Start Fresh** to clear the local resume state.
   Submit uses the receipts, types and descriptions shown in Matching. Previously scanned suggestions with a medium or high score, exact charge, compatible currency and purchase date within three days count as matches when the payment is available and uncontested. You can change the receipt in Matching before submitting. The attention list distinguishes conflicting amounts and shared payments from missing receipts. A partial submission includes only the ready lines.
   At Step 2 the app checks every page of the live Oracle card list. If some requested charges are unavailable, the app lists them in Activity and continues automatically with the matches. It leaves new, unrequested charges unchecked. An incomplete scan, ambiguous duplicates or zero matches still need attention. When you mark a partial named report as submitted, skipped charges stay in Uncategorized and receipt documents remain available.
   In Oracle's Business Expenses step, the app verifies the original transaction on each page before entering its expense type and justification or marking a receipt missing. If the description is blank, the expense type supplies the justification. The app pauses if it cannot verify a requested missing-receipt flag or Oracle returns an internal error. If that happens, check the line's **Details** or reopen Credit Card Expenses before retrying; do not create a second draft for the same charges.

**Scrape Transactions** opens a temporary wizard with the purpose **Scrape**.
The app reads the card pages without selecting charges or clicking Save, then
cancels the wizard. If Oracle won't advance without saving, cancel the operation.
Check Expenses Home if cancellation could not be verified. The app never deletes
Oracle drafts.

A completed refresh keeps existing transactions, receipt matches, approvals,
manual edits and report assignments. It adds only extra occurrences of a charge
with the same merchant, date, currency and amount. If Oracle shows fewer copies
of a charge, the app keeps the whole group for review. Use **Check in Oracle**
on Transactions to see affected rows and previously imported charges missing
from this scrape. Check saved or submitted reports before using those charges.
They clear from review when they reappear. Failed or cancelled scrapes leave
the local transaction list alone. Refresh only from the original Oracle account
and responsibility.

**Run Auto-Match (N)** and the provider dialog show how many unmatched
transactions will be checked. Matching uses the selected report and current
view, including search and status filters. The Dashboard and unfiltered Matching
draw from all reports. Auto-Match skips existing receipt links and transactions
marked receipt missing; use **Rescan** to revisit a specific match or **Suggest
Expense Types** on the Dashboard to fill remaining categories. If you scan
documents first, the unscanned documents prompt counts receipt files separately.
Receipt files are shared across reports, and matching respects existing payment
reservations.

Drop receipt images, PDFs, HTML documents (`.html` or `.htm`), or exported
email (`.eml`) onto any app tab, or use **Add Files** in
**Documents**. After importing, the app opens **Documents**, highlights the new
receipts, and scrolls to the first one. **Documents** is a shared receipt
library: selecting a report does not change the list or assign new imports.

Saved HTML receipts are read as static text without running scripts or loading
images or other resources. The app keeps the original HTML and attaches a
text-only PDF copy in Oracle. If receipt details are only available online or
stored as images inside the HTML, save the receipt as a PDF or image before adding it.

**Documents** shows one USD total from the Oracle transactions linked to the
visible receipts. Each transaction counts once.
Unmatched receipts don't contribute, and linked transactions without a usable USD
amount are flagged rather than converted or estimated.

Receipt details in the list remain visible while previews load. Rows in an
active scan are marked **Queued** or **Scanning**. Each row shows the new
details as soon as its result is saved, without rebuilding unrelated rows.
The sortable **Taken** column beside **Added** shows the camera capture date
from the original image metadata when available, even before scanning.
The **Scanned** column beside each thumbnail shows a green check for receipts
with saved scan results. Click its header to sort scanned and unscanned receipts.
The row spinner marks the receipt being scanned. **Matching** uses the same
spinner for transactions being evaluated and shows which transactions are
waiting for receipt scans. Its green scan check beside a linked receipt is
independent of whether the match has been accepted.

Scans show English translations of non-English vendor names and extracted
purchase text when available. Click **Show original** next to a translation to
see the scanned wording, or **Show English** to switch back. Amounts, currencies,
and matching evidence are unchanged. Use **Rescan** on older receipts to add translations.

Pinch or use Ctrl/Command + scroll to zoom an image or PDF preview in the
Documents right rail. Drag or scroll with two fingers to pan the zoomed receipt.
Double-click or choose **Fit receipt** to reset. Use the expand button if you
want the full-screen viewer instead.

Use **Clear Scan Data** in **Documents** to reset extracted details and edits for
all receipts, regardless of search. After you confirm, the
receipt files, transaction matches, and report assignments stay in place.
To clear just some receipts, select them and choose **Clear Scan Data** from the
selection toolbar instead. Use **Scan Unreviewed** to scan active receipts again.
Removing a receipt keeps its file on disk but excludes it from future scans and
matching unless you explicitly add it again. Submitted receipts are excluded
unless you choose to keep them or restore the report through History.

In **Transactions**, check the first row, then Shift-click another checkbox to
select all visible rows between them, including both endpoints. This follows the
current sort order and keeps your other selections.
Use **Assign to...** to put the selected transactions into an existing or new
report. The top **Report** dropdown shows new reports and updated transaction
counts without leaving the page.

In **Documents**, click a receipt to open its preview, or use its checkbox to
select it without opening the preview. Shift-click a receipt or checkbox to
select the range from the last selected receipt in the current view without
losing your other selections. The table header stays visible while you scroll.
Its checkbox selects all receipts in the current view, even when you search
or show only unavailable receipts. Use the toolbar above the list to
**Rescan**, **Remove**, or **Clear selection**.
**Matching** and **Transactions** put their bulk actions in the same place;
the side panel is reserved for an individual preview. Selecting or clearing
rows keeps the table in place. Switching previews does not scroll the list.

The **Matching** USD total includes only rows shown by the current report,
status filter, and search. Click **Amount (USD)** to rank largest first, then
again for smallest first. Refunds remain negative, and unavailable amounts sort
last both ways. The **Currency** column shows the original amount in parentheses
for non-USD charges. Converted USD amounts are estimates based on the
[ECB reference rate](https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html)
on the transaction date or the most recent published rate within the previous
week. They may differ from the amount your card issuer billed. Rows without a
usable USD amount are flagged and excluded from the total. The app downloads
public rates without sending transaction details.

Use **Choose receipt** in **Matching** to open a full-window receipt picker
with the same thumbnails and receipt details as **Documents**. Search by
vendor (original or English), filename, date, or amount. Suggested receipts
appear first with their scores and reasons when available. Click a row or
its **Assign** button to attach it. Submitted receipts and unavailable
originals aren't offered.

Open **Columns** above a workspace table to show or hide data columns. Selection
checkboxes and row action buttons stay available. Drag a header's right edge
to resize its column, or focus the edge and use the Left and Right arrow keys.
On narrow windows, scroll the table sideways. Layouts are saved separately for
each table in the current browser or desktop window; **Reset columns** restores
that table's defaults.

On wide windows, the **Documents** and **Matching** side panels resize the table
instead of covering it. Drag the divider to resize the panel, or focus it and use
the Left and Right arrow keys. **Widen panel** in Matching gives the preview more
room. On narrow windows, the preview opens over the lower-right corner without
scrolling the table. The title and close button stay visible while you scroll
through the panel.

In the Matching receipt panel, outlined **Accept** and **Reject** buttons are actions,
not selected states. Accepting changes the button to **Accepted** and updates approval
counts without navigating away, advancing selection, or resetting the receipt preview.
Items marked **Receipt Missing** can also be accepted in the panel or with bulk
**Approve**. They show an approval check without attaching a receipt. Bulk approval
still skips unmarked rows without an available receipt. **Unapprove** leaves the
missing flag in place; **Undo Receipt Missing** clears the flag and its approval.
Rejecting clears the match and shows **Rejected** while keeping the transaction
selected. The **A** / **R** shortcuts use the same behavior.
Scan results and review actions such as approving a suggestion or marking a
receipt missing keep the current row order and scroll position. Active filters
still hide rows that no longer qualify. If an update makes the current sort
inaccurate, its indicator clears; click a column heading to sort again.

### Optional cash and mileage expenses

- Use **Cash** in the left sidebar to add, edit, or delete a manual expense with its
  date, merchant/payee, amount, currency, expense type, and description/business purpose.
  Non-USD cash also requires the actual exchange rate in **USD per 1 receipt
  currency**. Oracle does not always supply a rate; the app never invents one.
  Existing non-USD drafts without a rate must be edited before inclusion.
- Use **Mileage** for a trip date, miles (up to three decimal places), and business
  purpose. The app automatically calculates a USD estimate using the
  [US IRS business mileage rate](https://www.irs.gov/tax-professionals/standard-mileage-rates)
  for the trip date, including midyear rate changes. Verified periods currently cover
  2024-2026; unsupported dates show an error instead of guessing a rate. This is an
  IRS estimate, **not yet a verified employer/Oracle reimbursement rate**.
- Either type can be assigned to an existing report or left unassigned. Create a
  report from Transactions if needed. Drafts persist locally in
  `~/.expense-automator/manual_expenses.json`, separate from scraped transactions
  and credit-card submission data.
- **Matching** includes both kinds of drafts. Use **All (no filter)** or
  **Uncategorized** for drafts without an available report. **Auto-Match** and
  **Rescan** compare cash receipts by merchant, date, and amount in the same currency.
  For mileage, a record with the same printed trip date and miles is a possible
  match for you to confirm. The IRS estimate is not a receipt amount. Rescan older
  trip records in **Documents** to extract the printed distance.
- **Match details** suggests descriptions from the draft details and, when
  available, the linked receipt. Review and save a suggestion to update the
  draft's business purpose; matching never replaces it automatically. Draft
  receipt links are local and are not uploaded by the Oracle cash/mileage workflow.
- **Submit Report** includes eligible cash and mileage drafts in the same Oracle
  report as the card charges. Both are selected by default; uncheck an expense type
  on **Submit** to leave it out. A report with just cash and mileage also uses
  **Submit Report**. **Uncategorized** shows unassigned drafts and drafts
  whose previous report is unavailable; **All (no filter)** also shows drafts
  assigned to active reports. Verify that drafts from unavailable reports were not previously
  claimed. The app excludes submitted manual entries from Matching and new submissions.
  Their retained records are labeled **Recorded as submitted** in Cash and Mileage.
  Selected drafts are added to Step 4's Receipt-Based Expenses / Mileage Expenses
  tables, saved, and read back for verification. Cash uses an exact Oracle expense
  type and receipt currency; merchant/payee is saved in Details' Merchant Name
  field and included in the justification. Mileage sends the trip distance in
  Miles and uses **Details → Calculate Amount → Return** before saving, leaving
  the rate and reimbursement to Oracle rather than copying the local IRS estimate.
  Saved cash conversion and mileage reimbursement are checked against the amount/
  distance and rate, including USD cent rounding.
  Justifications include a stable `[EA:...]` draft identifier to prevent duplicate
  entry on retries. Existing identified rows are verified, not overwritten.
  If you edit a draft already entered in Oracle, reconcile the existing Oracle row
  before retrying; automation will not silently overwrite it.
- If Oracle cannot verify a selected cash or mileage entry, automation pauses rather
  than preparing a report without it. The app removes a partial row only when it can
  verify the cleanup. If Oracle blocks Next at Step 4, successfully saved rows stay
  in the draft. When resuming past Step 4 without verification, return to **Cash and
  Other Expenses** in Oracle and try again. Only the user clicks Submit in Oracle.
  Drafts remain saved even when their report is removed or marked submitted; use
  their Cash/Mileage screen to reassign or delete them.
- Cash save/read-back (including Merchant Name), mileage calculation/save, and
  removal/save cleanup have been verified against the live Step 4 page.
  Required-field layouts were inspected for all 18 available cash expense types,
  and temporary cash/mileage entries reached Allocations and Review. Foreign-currency
  entry was verified with an explicit exchange rate. Step 4 recovery checks the
  actual destination, not just whether Next was clicked.
  Oracle Review errors are surfaced as warnings, not hidden by a successful
  navigation. Employer policy can still block final submission: for example,
  Oracle rejects cash-only reports while older credit-card transactions remain
  outstanding. Cash/mileage automation supplements a ready credit-card report;
  final approval and policy acceptance cannot be guaranteed by field entry.
  Field discovery uses rendered table headers and dropdown labels, not Oracle's
  session-encoded option values. A portal with
  different fields or mandatory Details data will produce an explicit warning
  instead of guessing. Cash/mileage currently supplement a ready credit-card report.
- Both screens are optional. Skipping them leaves the existing credit-card scraping,
  matching, and submission workflow unchanged.

---

## Troubleshooting

| Problem | Fix |
|---------|-----|
| `python3: command not found` (Mac) | Re-run `brew install python@3.12` or use `python` instead of `python3`. |
| `python: command not found` (Windows) | Re-install Python and make sure **"Add python.exe to PATH"** is checked. |
| `(.venv-rpa)` disappeared from my prompt | You closed the terminal. Re-activate: `source .venv-rpa/bin/activate` (Mac) or `.venv-rpa\Scripts\Activate.ps1` (Windows). |
| `pip: command not found` | Make sure the virtual environment is activated (see above). |
| Port 8080 already in use | Another instance is running. Close it, or the app will handle it automatically. |
| macOS asks for permission to control Photos | Click **OK** — the app needs this to export receipt images from Apple Photos. |

---

## Notes

- App data (settings, browser profile) is stored in `~/.expense-automator`.
- The automated browser stays open after each step so you can watch and verify what it did before moving on — nothing happens behind the scenes.
