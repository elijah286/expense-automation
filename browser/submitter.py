"""
Oracle expense report submission via Playwright CDP.

Extends TransactionScraper with the full submission workflow:
Step 1  General Information (template, purpose, approver)
Step 2  Select credit-card transactions belonging to this report
Step 3  Set expense types per line
Step 4  Optionally enter cash and mileage expenses
Step 5  Click Next (no user action required)
Step 6  Attach receipt files
Final   Leave the report open for the user to review and submit
"""

from __future__ import annotations

import re
import shutil
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from playwright.sync_api import Error as PlaywrightError, Frame

from browser.reliability import (
    CardSelectionReview,
    OracleDraftChooser,
    OracleDraftNotVerified,
    OracleDraftOption,
    OracleDraftReview,
    OracleOperationCancelled,
)
from browser.scraper import TransactionScraper, _blob_shows_wizard_step
from browser.manual_entry import ManualCleanupError, ManualSubmissionLine, OracleManualEntry
from expense_match_normalize import normalize_date_for_match, normalize_merchant
from matching.receipt_details import valid_rich_description
from receipt_html import HTML_RECEIPT_EXTENSIONS, render_html_receipt_pdf
from receipt_previews import PDF_RENDERER

APP_DIR = Path.home() / ".expense-automator"
_ORACLE_PURPOSE_LIMIT = 30


def shorten_oracle_purpose(purpose: str, *, field_max_length: int = -1) -> str:
    """Keep new titles compact for Oracle's report list, without losing the date."""
    limit = min(_ORACLE_PURPOSE_LIMIT, field_max_length) if field_max_length >= 0 else _ORACLE_PURPOSE_LIMIT
    purpose = " ".join(purpose.split())
    if not purpose:
        raise RuntimeError("The Oracle report name cannot be blank.")
    if len(purpose.encode("utf-16-le")) <= 2 * limit:
        return purpose

    dated = re.search(r" - [0-9]{4}-[0-9]{2}-[0-9]{2}$", purpose)
    name = purpose[:dated.start()] if dated else purpose
    suffix = dated.group() if dated else ""
    available = max(0, limit - len(suffix))
    # HTML maxlength counts UTF-16 code units.
    prefix = name.encode("utf-16-le")[:2 * available].decode("utf-16-le", errors="ignore")
    if not prefix:
        raise RuntimeError(f"Oracle's Purpose limit of {limit} characters is too short for the report name.")
    if len(prefix) < len(name) and name[len(prefix)] != " ":
        prefix = prefix.rpartition(" ")[0] or prefix
    return prefix.rstrip() + suffix


@dataclass
class SubmissionLine:
    """One transaction line to submit with its receipt and classification."""

    line_id: str
    merchant_name: str
    transaction_date: str
    amount: str
    currency: str
    expense_type: str
    receipt_path: str | None = None
    receipt_missing: bool = False
    page_index: int | None = None
    row_index: int | None = None
    description: str = ""
    description_overridden: bool = False
    scrape_issue: str = ""


@dataclass
class SubmissionPayload:
    """Everything needed to submit a report through the Oracle wizard."""

    report_name: str
    approver: str
    lines: list[SubmissionLine] = field(default_factory=list)
    manual_lines: list[ManualSubmissionLine] = field(default_factory=list)
    confirm_partial: Callable[[CardSelectionReview], bool] | None = None
    require_existing_report: bool = False
    oracle_report_number: str = ""
    new_report_name: str = ""
    find_existing_report: bool = True
    choose_draft: OracleDraftChooser | None = None
    manual_only: bool = False


def _card_amount(value: str, currency: str) -> tuple[Decimal, str] | None:
    codes = re.findall(r"[A-Za-z]+", value)
    if len(codes) > 1 or (codes and len(codes[0]) != 3):
        return None
    embedded = codes[0].upper() if codes else ""
    currency = currency.strip().upper()
    if currency and (not re.fullmatch(r"[A-Z]{3}", currency) or (embedded and embedded != currency)):
        return None
    text = re.sub(r"^[A-Za-z]{3}\s*|\s*[A-Za-z]{3}$", "", value.strip())
    text = re.sub(r"[$\u00a3\u20ac\u00a5]|\s+", "", text).replace("\u2212", "-")
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    if re.fullmatch(r"[+-]?\d+,\d{1,2}", text):
        text = text.replace(",", ".")
    if not re.fullmatch(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", text):
        return None
    return Decimal(text.replace(",", "")), currency or embedded


def _charge_key(merchant: str, date: str, amount: str, currency: str) -> tuple[str, str, Decimal, str]:
    value = _card_amount(amount, currency)
    if not merchant.strip() or not date.strip() or not value:
        raise RuntimeError(f"Could not verify the transaction for {merchant} on {date} ({amount} {currency}).")
    return normalize_merchant(merchant), normalize_date_for_match(date), *value


def _line_key(line: SubmissionLine) -> tuple[str, str, Decimal, str]:
    return _charge_key(line.merchant_name, line.transaction_date, line.amount, line.currency)


def _interchangeable(lines: list[SubmissionLine]) -> bool:
    """Only identical Oracle edits and attachments can safely be assigned in either order."""
    return len({
        (line.expense_type, line.description, line.description_overridden, line.receipt_missing, line.receipt_path)
        for line in lines
    }) == 1


def _is_step3_transaction(row: dict, line: SubmissionLine) -> bool:
    if normalize_merchant(row["merchant"]) != normalize_merchant(line.merchant_name):
        return False
    actual = _card_amount(row["amount"], row["currency"])
    expected = _card_amount(line.amount, line.currency)
    if not actual or not expected or actual[0] != expected[0]:
        return False
    if actual[1] and expected[1] and actual[1] != expected[1]:
        return False
    return not row["date"] or normalize_date_for_match(row["date"]) == normalize_date_for_match(line.transaction_date)


class ReportSubmitter(TransactionScraper):
    """Drives the Oracle iExpenses wizard to create and submit an expense report."""

    # ------------------------------------------------------------------
    # Existing report detection (update-or-create flow)
    # ------------------------------------------------------------------

    _ORACLE_REPORT_TABLE_JS = r"""
({purpose, number, kind, action, expectedToken, excludedNumbers}) => {
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const norm = t => clean(t).toLowerCase();
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  const usable = el => visible(el) && !el.closest(':disabled, [aria-disabled="true"], [disabled]');
  const reports = Array.from(document.querySelectorAll('table')).filter(visible).flatMap(table => {
    const headers = Array.from(table.rows[0]?.cells || [], cell => norm(cell.getAttribute('colheadertxt') || cell.innerText));
    const name = headers.indexOf('purpose');
    const id = headers.indexOf('report number');
    const update = headers.indexOf('update');
    const status = headers.indexOf('report status');
    if (name < 0 || (update < 0 && (id < 0 || status < 0))) return [];
    return [{table, headers, name, id, update, status, kind: update >= 0 ? 'editable' : 'submitted'}];
  });
  const candidates = reports.filter(entry => entry.kind === kind);
  if (!candidates.length) return null;
  if (candidates.length > 1) return {state: 'blocked'};
  const {table, headers, name, id, update, status} = candidates[0];
  const text = (row, column) => clean(row.cells[column]?.innerText);
  const updateControl = row => Array.from(
    row.cells[update]?.querySelectorAll('a, button, [role="button"], input[type="image"], img[onclick]') || []
  ).find(usable);
  const rows = Array.from(table.rows).slice(1).filter(row => visible(row) && row.cells.length > name);

  let nav = {};
  for (let parent = table; parent && parent !== document.body; parent = parent.parentElement) {
    if (reports.some(entry => entry.table !== table && parent.contains(entry.table))) break;
    const controls = Array.from(parent.querySelectorAll('a, button, [role="link"]')).filter(usable);
    const control = label => controls.find(el => [el.innerText, el.getAttribute('aria-label'),
      el.getAttribute('title'), el.querySelector('img')?.alt]
      .some(value => new RegExp(`^${label}(?: \\d+)?$`, 'i').test(clean(value))));
    nav = {next: control('next'), previous: control('previous')};
    if (nav.next || nav.previous) break;
  }
  const page = {token: JSON.stringify(rows.map(row => [text(row, id), text(row, name), text(row, status)])),
    next: !!nav.next, previous: !!nav.previous};
  if (expectedToken && page.token !== expectedToken) return {...page, state: 'blocked'};
  if (action === 'next' || action === 'previous') {
    nav[action]?.click();
    return page;
  }
  if (action === 'inspect') return page;
  if (action === 'list') {
    const detailHeading = /^(?:(?:last update |creation |created |report |expense report |submitted )?date|last updated|(?:report )?status|(?:report )?total(?: amount)?|reimbursement amount)(?: \([^)]*\))?$/;
    const columns = headers.flatMap((header, i) => detailHeading.test(header) ? [i] : []);
    const drafts = rows.flatMap(row => {
      const number = text(row, id).toUpperCase();
      if (!/^[A-Z0-9][A-Z0-9-]{0,39}$/.test(number) || !updateControl(row)) return [];
      const cell = row.cells[name];
      const displayed = text(row, name);
      const prefix = norm(displayed).replace(/(?:\.{3}|\u2026)$/, '').trimEnd();
      const title = prefix && prefix !== norm(displayed) ?
        [cell, ...cell.querySelectorAll('[title]')].map(e => clean(e.getAttribute('title')))
          .find(value => norm(value).length > prefix.length && norm(value).startsWith(prefix)) : '';
      const details = columns.flatMap(i => {
        const label = clean(table.rows[0].cells[i].getAttribute('colheadertxt') || table.rows[0].cells[i].innerText);
        const value = text(row, i);
        return value ? [`${label}: ${value}`] : [];
      });
      return [{number, purpose: title || displayed, details}];
    });
    return {...page, state: 'listed', drafts};
  }

  const wanted = norm(purpose);
  const excluded = new Set(excludedNumbers.map(norm));
  // Oracle may send only the truncated Purpose, not the full value in a tooltip.
  const clippedPrefix = row => {
    const value = norm(text(row, name));
    return /(?:\.{3}|\u2026)$/.test(value) ? value.replace(/(?:\.{3}|\u2026)$/, '').trimEnd() : '';
  };
  const matches = rows.flatMap(row => {
    if (number) return norm(text(row, id)) === norm(number) ? [{row, exact: true}] : [];
    if (kind === 'editable' && excluded.has(norm(text(row, id)))) return [];
    const prefix = clippedPrefix(row);
    if (!prefix) return wanted && norm(text(row, name)) === wanted ? [{row, exact: true}] : [];
    if (!wanted.startsWith(prefix)) return [];
    const cell = row.cells[name];
    const exact = [cell, ...cell.querySelectorAll('[title], [aria-label]')].some(el =>
      [el.getAttribute('title'), el.getAttribute('aria-label')].some(value => norm(value) === wanted));
    return [{row, exact}];
  });
  if (matches.length > 1) return {...page, state: 'blocked'};
  if (matches.length === 1) {
    const {row, exact} = matches[0];
    const reportNumber = text(row, id);
    if (!exact && (kind !== 'editable' || !reportNumber)) return {...page, state: 'clipped'};
    if (kind === 'editable') {
      const control = updateControl(row);
      if (!control) return {...page, state: 'blocked'};
      if (action !== 'open') return {...page, state: 'match', number: reportNumber};
      control.click();
      return {...page, state: exact ? 'opened' : 'verify', number: reportNumber};
    }
    const submitted = /^(submitted|pending .*approval|approved|payment in progress|pending payment|ready for payment|paid)$/i.test(text(row, status));
    return {...page, state: submitted ? 'submitted' : 'blocked', number: reportNumber};
  }
  return {...page, state: 'absent'};
}
"""

    def _open_matching_report(
        self, purpose: str, number: str, *, check_submitted: bool, excluded_editable: tuple[str, ...] = (),
        choose_draft: OracleDraftChooser | None = None, submitted_only: bool = False,
    ) -> tuple[str, str]:
        """Find a matching report or offer editable drafts without opening one until selected."""
        page = self.browser_page
        if page is None:
            raise RuntimeError("Browser page not available.")

        def find_table(kind: str) -> tuple[Frame | None, dict]:
            for frame in page.frames:
                if result := read(frame, kind, "inspect"):
                    return frame, result
            return None, {}

        def read(frame: Frame, kind: str, action: str, *, expected_token: str | None = None) -> dict | None:
            return frame.evaluate(self._ORACLE_REPORT_TABLE_JS, {
                "purpose": purpose, "number": number, "kind": kind, "action": action,
                "expectedToken": expected_token, "excludedNumbers": excluded_editable,
            })

        def move(frame: Frame, kind: str, data: dict, direction: str) -> tuple[Frame, dict]:
            read(frame, kind, direction)
            self._wait_for_oracle_page_stable(settle_ms=600)
            next_frame, next_page = find_table(kind)
            if next_frame is None or next_page.get("token") == data["token"]:
                raise RuntimeError("Oracle did not advance the expense report list. Retry from Expenses Home.")
            return next_frame, next_page

        deadline = time.monotonic() + 15.0
        while not (find_table("editable")[0] or find_table("submitted")[0]):
            if time.monotonic() >= deadline:
                self.set_status("Oracle's expense report tables did not appear.")
                return "absent", ""
            page.wait_for_timeout(300)

        kinds = ("editable", "submitted") if check_submitted and not choose_draft else ("editable",)
        if submitted_only:
            kinds = ("submitted",)
        for kind in kinds:
            frame, data = find_table(kind)
            if frame is None:
                continue
            for _ in range(10):
                if not data.get("previous"):
                    break
                frame, data = move(frame, kind, data, "previous")
            else:
                raise RuntimeError("Could not reach the first page of Oracle's expense report list.")

            match: dict = {}
            clipped = False
            drafts: dict[str, OracleDraftOption] = {}
            for _ in range(10):
                action = "list" if choose_draft else ("open" if number and kind == "editable" else "find")
                found = read(frame, kind, action)
                if found is None:
                    raise RuntimeError("Oracle's expense report list disappeared. Retry from Expenses Home.")
                data = found
                state = data["state"]
                if state in ("opened", "blocked") or (number and state == "submitted"):
                    return state, data.get("number", "")
                if choose_draft:
                    for entry in data["drafts"]:
                        option = OracleDraftOption(entry["number"], entry["purpose"], tuple(entry["details"]))
                        if option.number in drafts:
                            return "blocked", ""
                        drafts[option.number] = option
                if state in ("match", "submitted"):
                    if match:
                        return "blocked", ""
                    match = data
                clipped |= state == "clipped"
                if not data.get("next"):
                    break
                frame, data = move(frame, kind, data, "next")
            else:
                raise RuntimeError("Too many Oracle report pages to verify the match. Use its report number from Expenses Home.")

            if choose_draft:
                if not drafts:
                    return "absent", ""
                selected = choose_draft(OracleDraftReview(purpose, tuple(drafts.values())))
                if selected is None:
                    raise OracleOperationCancelled("No Oracle draft selected.")
                if selected not in drafts:
                    raise OracleDraftNotVerified("Oracle could not verify the selected draft. No report was changed.")
                state, opened = self._open_matching_report(purpose, selected, check_submitted=False)
                if state != "opened":
                    raise OracleDraftNotVerified(
                        "The selected Oracle draft is no longer editable. No report was changed. "
                        "Run Submit again to see the current list."
                    )
                return state, opened

            if clipped:
                return "clipped", ""
            if match:
                if kind == "submitted":
                    return "submitted", match["number"]
                for _ in range(10):
                    if data["token"] == match["token"]:
                        opened = read(frame, kind, "open", expected_token=match["token"])
                        if opened and opened["state"] in ("opened", "verify"):
                            return opened["state"], opened["number"]
                        break
                    if not data.get("previous"):
                        break
                    frame, data = move(frame, kind, data, "previous")
                raise RuntimeError("Oracle's expense report list changed before the draft could be reopened.")
        return "absent", ""

    def _confirmed_submission_number(self, expected_number: str) -> str:
        page = self.browser_page
        if page is None or page.is_closed():
            return ""
        numbers = set()
        for frame in page.frames:
            if not frame.get_by_role("heading", name="Confirmation", exact=True).count():
                continue
            text = frame.locator("body").inner_text(timeout=1200)
            numbers.update(number.upper() for number in re.findall(
                r"^[ \t]*Expense report number[ \t]+([A-Z0-9][A-Z0-9-]{0,39})"
                r"(?:[ \t]+for[ \t]+[^\n]+?)?[ \t]+(?:has been|was(?: previously)?)[ \t]+submitted\b",
                text, re.IGNORECASE | re.MULTILINE,
            ))
        if numbers:
            if len(numbers) == 1 and (not expected_number or expected_number.upper() in numbers):
                return numbers.pop()
            return ""
        if expected_number and self._body_contains_text("Track Submitted Expense Reports"):
            state, number = self._open_matching_report("", expected_number, check_submitted=True, submitted_only=True)
            if state == "submitted":
                return number
        return ""

    def _return_to_expenses_home(self) -> bool:
        if not self._detect_wizard_step():
            return True
        assert self.browser_page is not None
        links = [
            link for frame in self.browser_page.frames
            for link in frame.get_by_role("link", name="Expenses Home", exact=True).all()
        ]
        if len(links) != 1:
            return False
        links[0].click(timeout=5000)
        self._wait_for_oracle_page_stable(settle_ms=600)
        return not self._detect_wizard_step()

    def _set_oracle_purpose(self, purpose: str, *, resuming: bool) -> str:
        field = self._visible_purpose_field()
        if field is None:
            raise RuntimeError("Could not identify a unique visible Purpose field in Oracle.")
        if resuming and (current := field.input_value(timeout=1200)).strip():
            if not self._same_purpose(current, purpose):
                raise RuntimeError(
                    "The open Oracle wizard has a different Purpose. Confirm the exact Oracle report "
                    "number and reopen the draft from Submit."
                )
            return purpose

        purpose = shorten_oracle_purpose(purpose, field_max_length=field.evaluate("(el) => el.maxLength"))
        self.set_status(f"Setting purpose: {purpose}")
        if not self.fill_purpose_in_any_frame(purpose, target=field):
            raise RuntimeError("Oracle did not retain the full Purpose. Check the Purpose field and retry.")
        return purpose

    # ------------------------------------------------------------------
    # Step 2 — select / deselect credit-card transactions
    # ------------------------------------------------------------------

    @staticmethod
    def _step2_line_locator(line: SubmissionLine) -> tuple[int | None, int | None]:
        # Legacy IDs encode obsolete coordinates when a charge was not seen.
        if line.scrape_issue:
            return None, None
        if line.page_index is not None and line.row_index is not None:
            return (line.page_index, line.row_index)
        m = re.fullmatch(r"p(\d+):r(\d+)", line.line_id)
        if not m:
            return (None, None)
        return (int(m.group(1)), int(m.group(2)))

    # Re-read the same table in the same frame immediately before clicking.
    # Never use a cached row number to identify a charge, or click a header.
    _SYNC_CARD_SELECTION_JS = """
({expected, wanted, keepSelected, requireUnselected}) => {
    const read = """ + TransactionScraper._STEP2_CREDIT_TABLE_SNAPSHOT_JS + """;
    const live = read();
    if (!live.ok || live.empty || live.unreadableRows || live.rows.length !== wanted.length ||
        JSON.stringify(live.pageRange) !== JSON.stringify(expected.pageRange) ||
        JSON.stringify(live.rows) !== JSON.stringify(expected.rows)) {
        throw Error("Oracle changed the transaction table during selection. Retry Step 2.");
    }
    const table = document.querySelectorAll('table')[live.tableIndex];
    const rows = table.tBodies.length ? table.tBodies[0].querySelectorAll('tr') : table.rows;
    const boxes = live.rows.map(({row_index}) => {
        const controls = rows[row_index].querySelectorAll('input[type="checkbox"]');
        const box = controls[0];
        if (controls.length !== 1 || !box.getClientRects().length ||
            getComputedStyle(box).visibility === 'hidden') {
            throw Error("Could not verify a transaction checkbox in Oracle.");
        }
        return box;
    });
    if (requireUnselected && boxes.some(box => box.checked)) {
        throw Error("This Oracle draft contains card charges. Use a separate cash/mileage-only draft.");
    }
    const target = wanted.map((want, i) => want || (keepSelected && boxes[i].checked));
    let cleared = 0;
    for (const [i, box] of boxes.entries()) {
        if (box.checked === target[i]) continue;
        if (!box.isConnected || box.matches(':disabled')) {
            throw Error("Oracle transaction checkbox unavailable. Check the selection and retry.");
        }
        box.click();
        if (!target[i]) cleared++;
    }
    if (boxes.some((box, i) => !box.isConnected || box.checked !== target[i])) {
        throw Error("Oracle did not retain the requested transaction selection.");
    }
    return cleared;
}
"""

    def _select_step2(self, payload: SubmissionPayload, summary: dict[str, Any]) -> None:
        """Reconcile a complete read-only snapshot before touching any checkboxes."""
        self._scrape_credit_card_transactions()
        snapshot = self._scraped_expense_lines
        live_keys = [
            _charge_key(row["merchant_name"], row["transaction_date"], row["amount"], row["currency"])
            for row in snapshot
        ]
        counts = Counter(live_keys)
        if not payload.lines and not payload.manual_only:
            raise RuntimeError("No card transactions were requested.")
        requested = [(_line_key(line), line) for line in payload.lines]
        groups = defaultdict(list)
        for key, line in requested:
            groups[key].append(line)

        # If only some copies are available, no row position tells us which
        # receipt belongs to the surviving charge. Leave the whole group out.
        reasons = {}
        for key, group in groups.items():
            if not counts[key]:
                reasons[key] = "Unavailable in Oracle Step 2"
            elif counts[key] != len(group) or not _interchangeable(group):
                reasons[key] = "Cannot distinguish identical charges"
        included = [line for key, line in requested if key not in reasons]
        excluded = [(key, line) for key, line in requested if key in reasons]
        if excluded:
            review = CardSelectionReview(len(included), len(snapshot), tuple(
                f"{line.transaction_date} · {line.merchant_name} · {key[2]} {key[3]} — {reasons[key]}"
                for key, line in excluded
            ))
            details = "\n".join(review.excluded)
            # Only a complete scan can establish absence. An available row
            # with ambiguous ownership still needs an explicit decision.
            ambiguous = any(counts[key] for key in reasons)
            if not included or (ambiguous and payload.confirm_partial is None):
                raise RuntimeError(
                    f"Step 2: {review.message} Check the card account and saved drafts in Oracle. "
                    "Cancel and refresh Transactions to review these charges before retrying.\n" + details
                )
            if ambiguous and payload.confirm_partial is not None:
                self.set_status(f"REVIEW REQUIRED: {review.message}\n{details}")
                if not payload.confirm_partial(review):
                    raise OracleOperationCancelled("Card selection cancelled.")
            else:
                self.set_status(
                    f"Step 2: {review.message} Skipping {len(excluded)} unavailable charge(s). "
                    f"They remain in the app.\n{details}"
                )

        wanted = set(groups).difference(reasons)
        cleared = 0

        def apply_page(frame: Frame, page: dict) -> None:
            nonlocal cleared
            end = len(self._scraped_expense_lines)
            start = end - len(page["rows"])
            page_range = page.get("pageRange")
            total = page_range[2] if page_range else end
            if total != len(snapshot) or self._scraped_expense_lines[start:end] != snapshot[start:end]:
                raise RuntimeError("Oracle changed the transaction list. Retry Step 2 to verify the new list.")
            cleared += frame.evaluate(self._SYNC_CARD_SELECTION_JS, {
                "expected": {"rows": page["rows"], "pageRange": page.get("pageRange")},
                "wanted": [key in wanted for key in live_keys[start:end]],
                "keepSelected": bool(summary.get("is_update") or summary.get("resumed_from_step")),
                "requireUnselected": payload.manual_only and bool(summary.get("is_update") or summary.get("resumed_from_step")),
            })

        self.set_status("Step 2: applying the verified card selection…")
        self._scrape_credit_card_transactions(on_page=apply_page)
        if self._scraped_expense_lines != snapshot:
            raise RuntimeError("Oracle changed the transaction list. Retry Step 2 to verify the new list.")
        # Commit the subset only once both passes agree. A retry after a
        # changed page must reconcile the entire request again.
        if excluded:
            summary.setdefault("excluded_card_line_ids", []).extend(line.line_id for _, line in excluded)
            payload.lines = included
        summary.update(transactions_selected=len(included), transactions_deselected=cleared)
        self.set_status(f"Step 2: selected {len(included)} transactions and cleared {cleared} extra selections.")

    # ------------------------------------------------------------------
    # Step 3 — expense type assignment
    # ------------------------------------------------------------------

    # Read the same values while scanning and immediately before editing.
    # Oracle headings can contain <br> and hidden sort controls, and the
    # Date cell contains an input alongside a calendar icon.
    _STEP3_CELL_READERS_JS = r"""
  const clean = (value) => (value || '').replace(/\s+/g, ' ').trim();
  const heading = cell => clean(cell.getAttribute('colheadertxt') || cell.innerText).toLowerCase();
  const dateValue = cell => {
    const field = cell?.querySelector('input:not([type]), input[type="text"], input[type="date"]');
    return clean(field ? field.value : cell?.innerText);
  };
  const verifiedRow = row => {
    const table = document.querySelectorAll('table')[row.tableIndex];
    const tr = table?.rows[row.rowIndex + 1];
    if (!tr || !tr.getClientRects().length) return null;
    const text = column => clean(tr.cells[column]?.innerText);
    if (Number(text(row.lineColumn)) !== row.lineNo || text(row.merchantColumn) !== row.merchant ||
        text(row.amountColumn) !== row.amount || dateValue(tr.cells[row.dateColumn]) !== row.date ||
        text(row.currencyColumn) !== row.currency) return null;
    return tr;
  };
"""

    _APPLY_EXPENSE_TYPE_JS = r"""
([row, label, description, descriptionOverridden]) => {
""" + _STEP3_CELL_READERS_JS + r"""
  const tr = verifiedRow(row);
  if (!tr) return null;
  const headers = Array.from(tr.closest('table').rows[0].cells, heading);
  const cells = tr.cells;

  const ei = headers.findIndex(t => t.includes('expense type'));
  const ji = headers.findIndex(t => t.includes('justification'));
  const select = cells?.[ei]?.querySelector('select');
  const input = cells?.[ji]?.querySelector('input:not([type]), input[type="text"], textarea');
  if (!select || !input || select.disabled) return null;
  const options = Array.from(select.options).filter(
    o => !o.disabled && !o.closest('optgroup')?.disabled && clean(o.textContent) === label
  );
  if (options.length !== 1) return {error: 'The exact expense type is not available in Oracle.'};
  const option = options[0];
  const previous = clean(select.selectedOptions[0]?.textContent);
  const existing = input.value;
  const preserve = !descriptionOverridden && existing.trim() &&
    clean(existing) !== previous && clean(existing) !== label;
  const tooLong = Boolean(description && input.maxLength >= 0 && description.length > input.maxLength);
  const wanted = preserve ? existing : (description && !tooLong ? description : label);
  if (wanted !== existing && (input.readOnly || input.disabled ||
      (input.maxLength >= 0 && wanted.length > input.maxLength))) {
    return {error: 'Oracle could not accept the justification.'};
  }

  if (select.selectedOptions[0] !== option) {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'selectedIndex').set.call(select, option.index);
    for (const event of ['change', 'input', 'blur']) select.dispatchEvent(new Event(event, {bubbles: true}));
  }
  if (!input.isConnected || select.selectedOptions[0] !== option) return null;
  if (input.value !== wanted) {
    const prototype = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    input.focus();
    Object.getOwnPropertyDescriptor(prototype, 'value').set.call(input, wanted);
    input.dispatchEvent(new Event('input', {bubbles: true}));
    input.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true, key: 'End'}));
    for (const event of ['change', 'blur']) input.dispatchEvent(new Event(event, {bubbles: true}));
  }
  if (!input.isConnected || input.value !== wanted) return null;
  return {description: input.value, descriptionTooLong: tooLong && !preserve};
}
"""

    def _nudge_step3_table(self, frame: Frame) -> None:
        """Scroll each row into view so Oracle/ADF lazily attaches <select> options."""
        try:
            frame.evaluate("""
() => {
  const normalize = (v) => (v || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  for (const table of document.querySelectorAll('table')) {
    const hr = table.querySelector('tr');
    if (!hr) continue;
    const ht = Array.from(hr.querySelectorAll('th, td')).map(c => normalize(c.textContent || ''));
    if (!ht.some(t => t.includes('expense type'))) continue;
    for (const tr of Array.from(table.querySelectorAll('tr')).slice(1)) {
      try { tr.scrollIntoView({ block: 'center', inline: 'nearest' }); } catch (e) {}
    }
  }
  return true;
}
""")
        except Exception:
            pass

    def _step3_table_can_advance(self) -> bool:
        """Check if the Step 3 Business Expenses table has a clickable
        'Next N' pagination link — same check used on Step 2."""
        return self._credit_card_table_pagination_can_advance()

    _SCRAPE_EXPENSE_TYPE_OPTIONS_JS = """
() => {
  const clean = (v) => (v || '').replace(/\\s+/g, ' ').trim();
  const norm = (v) => clean(v).toLowerCase();
  let best = [];
  const tables = Array.from(document.querySelectorAll('table'));
  for (const table of tables) {
    const headerRow = table.querySelector('tr');
    if (!headerRow) continue;
    const ht = Array.from(headerRow.querySelectorAll('th, td')).map(c => norm(c.textContent || ''));
    const ei = ht.findIndex(t => t.includes('expense type'));
    if (ei < 0) continue;
    const bodyRows = Array.from(table.querySelectorAll('tr')).slice(1);
    for (const tr of bodyRows) {
      const cells = Array.from(tr.querySelectorAll('td'));
      if (ei >= cells.length) continue;
      const select = cells[ei].querySelector('select');
      if (!select) continue;
      const opts = Array.from(select.options)
        .map(o => clean(o.textContent || ''))
        .filter(t => t && !/^select\\b/i.test(t) && !/^-+$/.test(t) && !/^please\\s+select/i.test(t));
      if (opts.length > best.length) best = opts;
    }
  }
  return best;
}
"""

    def _scrape_expense_type_options(self) -> list[str]:
        """Read the actual expense-type option labels from a Step 3 dropdown.

        Every row's expense-type ``<select>`` shares the same option list, so
        the longest list found across frames is returned.  Returns ``[]`` when
        no dropdown is present.
        """
        if not self.browser_page:
            return []
        best: list[str] = []
        seen_lower: set[str] = set()
        for frame in self.browser_page.frames:
            try:
                opts = frame.evaluate(self._SCRAPE_EXPENSE_TYPE_OPTIONS_JS)
            except Exception:
                continue
            if isinstance(opts, list) and len(opts) > len(best):
                deduped: list[str] = []
                seen_lower = set()
                for o in opts:
                    s = str(o or "").strip()
                    if not s:
                        continue
                    low = s.lower()
                    if low in seen_lower:
                        continue
                    seen_lower.add(low)
                    deduped.append(s)
                best = deduped
        return best

    def _apply_step3_card_details(self, frame: Frame, row: dict, line: SubmissionLine) -> dict[str, str]:
        line_no = row["lineNo"]
        if not _is_step3_transaction(row, line):
            raise RuntimeError(f"Oracle line {line_no} no longer matches the original transaction.")
        result = frame.evaluate(
            self._APPLY_EXPENSE_TYPE_JS,
            [row, line.expense_type, valid_rich_description(line.description), line.description_overridden],
        )
        if not isinstance(result, dict):
            raise RuntimeError(f"Could not verify the expense type and justification on Oracle line {line_no}.")
        if error := result.get("error"):
            raise RuntimeError(f"Oracle line {line_no}: {error}")
        if result.get("descriptionTooLong"):
            self.set_status(f"Oracle line {line_no}: the description did not fit; used the expense type label.")
        return {"expense_type": line.expense_type, "description": result["description"]}

    def _apply_expense_types_step3(
        self, lines: list[SubmissionLine],
    ) -> tuple[dict[int, SubmissionLine], dict[str, dict[str, str]]]:
        if not lines:
            return {}, {}
        self.scraped_expense_type_options = self._scrape_expense_type_options()
        all_rows = self._step3_scan_line_numbers()
        assignments: dict[int, SubmissionLine] = {}
        groups = defaultdict(list)
        for line in lines:
            groups[_line_key(line)].append(line)
        for group in groups.values():
            candidates = [row["lineNo"] for row in all_rows if _is_step3_transaction(row, group[0])]
            if (len(candidates) != len(group) or not _interchangeable(group)
                    or any(number in assignments for number in candidates)):
                raise RuntimeError(
                    "Could not uniquely identify a transaction in Oracle Business Expenses. "
                    "No categories or descriptions were applied. Check the rows in Oracle."
                )
            assignments.update(zip(candidates, group))

        self._step3_go_to_first_table_page()
        applied: dict[str, dict[str, str]] = {}
        for page_index in range(80):
            frame, rows = self._step3_visible_lines()
            if not frame:
                break
            self._nudge_step3_table(frame)
            self._wait_for_oracle_page_stable(settle_ms=400)
            frame, rows = self._step3_visible_lines()
            if not frame:
                break
            if not self.scraped_expense_type_options:
                self.scraped_expense_type_options = self._scrape_expense_type_options()
            self.set_status(f"Step 3: setting expense details (page {page_index + 1})...")
            for row in rows:
                line = assignments.get(row["lineNo"])
                if line and line.line_id not in applied:
                    applied[line.line_id] = self._apply_step3_card_details(frame, row, line)
            if len(applied) == len(assignments):
                return assignments, applied
            if not self._step3_table_can_advance() or not self.click_expense_table_pagination_next_in_any_frame():
                break
            self._wait_for_oracle_page_stable(settle_ms=600)
        raise RuntimeError("Not all Oracle lines could be reached to set their expense details.")

    # ------------------------------------------------------------------
    # Step 3 — receipt missing checkbox
    # ------------------------------------------------------------------

    _STEP3_LINE_NUMBERS_JS = """
() => {
""" + _STEP3_CELL_READERS_JS + """
  const tables = Array.from(document.querySelectorAll('table'));
  const results = [];
  for (let ti = 0; ti < tables.length; ti++) {
    const table = tables[ti];
    const hr = table.rows[0];
    if (!hr || !table.getClientRects().length || getComputedStyle(table).visibility === 'hidden') continue;
    const hc = Array.from(hr.cells, heading);
    const mi = hc.findIndex(t => t.includes('merchant'));
    let li = hc.findIndex(t => {
      if (t === 'line' || t === 'line #' || t === 'ln') return true;
      if (t.includes('airline') || t.includes('deadline')) return false;
      return /^line\\b/.test(t);
    });
    let ai = hc.findIndex(t => /^(original|receipt|transaction|expense)\\s*amount\\b/.test(t));
    if (ai < 0) ai = hc.findIndex(t => t === 'amount');
    const di = hc.findIndex(t => t === 'date' || /^(receipt|transaction|expense) date\\b/.test(t));
    const ci = hc.findIndex(t => t === 'currency' || /^(receipt|transaction|expense) currency\\b/.test(t));
    if (mi < 0 || li < 0 || ai < 0 || !hc.some(t => t.includes('expense type'))) continue;
    const bodyRows = Array.from(table.rows).slice(1);
    for (let ri = 0; ri < bodyRows.length; ri++) {
      const cells = bodyRows[ri].cells;
      // The Total row spans columns, so its amount can occupy the Line cell index.
      if (cells[0]?.colSpan > 1 || !bodyRows[ri].getClientRects().length) continue;
      const text = (idx) => clean(cells[idx]?.innerText);
      const lineNo = Number(text(li));
      if (!Number.isInteger(lineNo) || lineNo < 1) continue;
      results.push({
        lineNo, merchant: text(mi), amount: text(ai), date: dateValue(cells[di]), currency: text(ci),
        tableIndex: ti, rowIndex: ri, lineColumn: li, merchantColumn: mi,
        amountColumn: ai, dateColumn: di, currencyColumn: ci
      });
    }
    if (results.length) break;
  }
  return results;
}
"""

    _STEP3_CHECK_RECEIPT_MISSING_JS = """
() => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const labels = Array.from(document.querySelectorAll('label, td, span'));
  for (const el of labels) {
    const txt = norm(el.textContent || '');
    if (!txt.includes('receipt missing') && !txt.includes('original receipt missing'))
      continue;
    let cb = el.querySelector('input[type="checkbox"]');
    if (!cb) {
      const forId = el.getAttribute('for');
      if (forId) cb = document.getElementById(forId);
    }
    if (!cb) {
      let sib = el;
      for (let i = 0; i < 5 && sib; i++) {
        sib = sib.nextElementSibling;
        if (sib) {
          cb = sib.querySelector('input[type="checkbox"]');
          if (cb) break;
        }
      }
    }
    if (!cb) {
      const parent = el.closest('tr') || el.closest('td') || el.parentElement;
      if (parent) cb = parent.querySelector('input[type="checkbox"]');
    }
    if (cb) {
      if (!cb.checked && !cb.disabled) {
        cb.focus();
        cb.click();
      }
      return cb.isConnected && cb.checked;
    }
  }
  const checkboxes = Array.from(document.querySelectorAll('input[type="checkbox"]'));
  for (const cb of checkboxes) {
    const nearby = norm(
      (cb.closest('td') || cb.parentElement || {}).textContent || ''
    );
    if (nearby.includes('receipt missing')) {
      if (!cb.checked && !cb.disabled) {
        cb.focus();
        cb.click();
      }
      return cb.isConnected && cb.checked;
    }
  }
  return false;
}
"""

    def _step3_visible_lines(self) -> tuple[Frame | None, list[dict]]:
        if not self.browser_page:
            return None, []
        for frame in self.browser_page.frames:
            try:
                rows = frame.evaluate(self._STEP3_LINE_NUMBERS_JS)
            except PlaywrightError:
                continue
            if rows:
                return frame, rows
        return None, []

    def _step3_scan_line_numbers(self) -> list[dict]:
        """Read every Business Expenses row before assigning any transaction to it."""
        self._step3_go_to_first_table_page()
        self._wait_for_oracle_page_stable(settle_ms=500)

        all_lines: list[dict] = []
        seen: set[int] = set()
        for page_number in range(1, 81):
            _, rows = self._step3_visible_lines()
            numbers = {row["lineNo"] for row in rows}
            if not rows:
                raise RuntimeError(f"Could not read any Oracle Business Expenses rows on page {page_number}.")
            if len(numbers) != len(rows):
                raise RuntimeError(f"Duplicate Oracle Business Expenses line numbers on page {page_number}.")
            if seen & numbers:
                raise RuntimeError(f"Oracle Business Expenses page {page_number} repeated earlier line numbers.")
            if any(not row["merchant"] or not row["amount"] for row in rows):
                raise RuntimeError("An Oracle Business Expenses row is missing its merchant or transaction amount.")
            seen.update(numbers)
            all_lines.extend(rows)
            if not self._step3_table_can_advance():
                return all_lines
            if not self.click_expense_table_pagination_next_in_any_frame():
                break
            self._wait_for_oracle_page_stable(settle_ms=500)
        raise RuntimeError("Could not read all pages of Oracle Business Expenses.")

    def _step3_check_receipt_missing_on_detail(self) -> bool:
        """On the currently open detail form, tick 'Original Receipt Missing'."""
        if not self.browser_page:
            return False
        for fr in self.browser_page.frames:
            try:
                if fr.evaluate(self._STEP3_CHECK_RECEIPT_MISSING_JS):
                    return True
            except Exception:
                continue
        return False

    def _step3_mark_receipt_missing_lines(
        self, assignments: dict[int, SubmissionLine],
    ) -> int:
        """For every SubmissionLine with receipt_missing=True, navigate to
        its row in the Step 3 table, open Details, tick the 'Original
        Receipt Missing' checkbox, and Return."""
        if not self.browser_page:
            return 0

        target_line_nos = sorted(line_no for line_no, line in assignments.items() if line.receipt_missing)
        if not target_line_nos:
            return 0

        self.set_status(
            f"Step 3: marking receipt missing on line(s): {target_line_nos}"
        )

        def on_dialog(dialog):
            try:
                dialog.accept()
            except Exception:
                pass

        self.browser_page.on("dialog", on_dialog)
        marked = 0
        try:
            for line_no in target_line_nos:
                self._check_step3_internal_error()
                frame, row = self._step3_navigate_to_line_number(line_no)
                if not frame or not row or not _is_step3_transaction(row, assignments[line_no]):
                    raise RuntimeError(
                        f"Oracle line {line_no} could not be located to mark its receipt missing. "
                        "Return to Credit Card Expenses in Oracle and try again."
                    )

                if not frame.evaluate(self._STEP3_CLICK_DETAILS_JS, row):
                    raise RuntimeError(
                        f"Details for Oracle line {line_no} could not be opened. "
                        "Check the line in Credit Card Expenses and try again."
                    )
                self._wait_for_oracle_page_stable(timeout_s=15.0)

                import time as _t
                deadline = _t.monotonic() + 15
                detail_ready = False
                while _t.monotonic() < deadline:
                    self._check_step3_internal_error()
                    for fr in self.browser_page.frames:
                        try:
                            blob = fr.evaluate(
                                "() => (document.body && document.body.innerText) || ''"
                            )
                            if blob and "Return" in blob and "Receipt Missing" in blob:
                                detail_ready = True
                                break
                        except Exception:
                            continue
                    if detail_ready:
                        break
                    self.browser_page.wait_for_timeout(300)

                if not detail_ready:
                    raise RuntimeError(
                        f"Oracle did not open the receipt details for line {line_no}. "
                        "Return to Credit Card Expenses in Oracle and try again."
                    )

                if not self._step3_check_receipt_missing_on_detail():
                    raise RuntimeError(
                        f"Oracle did not confirm Original Receipt Missing for line {line_no}. "
                        "Check that box in Details, choose Return, then try again."
                    )

                self.browser_page.wait_for_timeout(500)
                self._step3_return_to_table()
                marked += 1
                self.set_status(
                    f"Step 3: checked receipt missing for line {line_no} "
                    f"({marked}/{len(target_line_nos)})"
                )
        finally:
            try:
                self.browser_page.remove_listener("dialog", on_dialog)
            except Exception:
                pass

        return marked

    # ------------------------------------------------------------------
    # Step 3 — return from detail form to table
    # ------------------------------------------------------------------

    def _step3_return_to_table(self, timeout_s: float = 20.0) -> None:
        """Click Return on the detail form, handle any dialog, and wait
        until the Step 3 table is actually visible again before returning."""
        if not self.browser_page:
            return
        import time as _t

        if not self._step3_click_return():
            raise RuntimeError("Could not return from Oracle line Details. Choose Return in Oracle, then try again.")
        self.browser_page.wait_for_timeout(1000)
        self._check_step3_internal_error()
        self._step3_dismiss_dialog_after_return()
        self._wait_for_oracle_page_stable()

        deadline = _t.monotonic() + timeout_s
        while _t.monotonic() < deadline:
            self._check_step3_internal_error()
            if self._step3_visible_lines()[1]:
                return
            self.browser_page.wait_for_timeout(300)
        raise RuntimeError("Oracle did not return to Credit Card Expenses. Open that step in Oracle and try again.")

    # ------------------------------------------------------------------
    # Step 3 — banner error detection and auto-fix
    # ------------------------------------------------------------------

    _STEP3_CURRENCY_ERROR_MARKERS = (
        "Exchange Rate will default to 1",
        "Receipt Currency is the same as the Reimbursement Currency",
    )

    def _step3_full_body_text(self) -> str:
        if not self.browser_page:
            return ""
        parts: list[str] = []
        for frame in self.browser_page.frames:
            try:
                parts.append(
                    frame.evaluate(
                        "() => (document.body && document.body.innerText) || ''"
                    ) or ""
                )
            except Exception:
                continue
        return "\n".join(parts)

    def _check_step3_internal_error(self) -> None:
        exception = re.search(
            r"(?m)^[ \t]*((?:java|javax|oracle)\.[\w.$]+(?:Exception|Error))(?=[: \t]*$|:)",
            self._step3_full_body_text(),
        )
        if exception:
            raise RuntimeError(
                "Oracle reported an internal error in Credit Card Expenses. "
                "Return to Step 2 in Oracle, then open Credit Card Expenses again without changing the selection.\n"
                f"Oracle error: {exception.group(1)}"
            )

    def _step3_banner_is_currency_error(self, chunk: str) -> bool:
        c = (chunk or "").lower()
        if not c.strip():
            return False
        if "expense type" in c and "please enter" in c:
            return False
        return any(m.lower() in c for m in self._STEP3_CURRENCY_ERROR_MARKERS)

    def _scrape_step3_banner_errors(self) -> list[tuple[int, str]]:
        """Parse ``Line N Error -`` segments from the Step 3 yellow banner.

        Returns list of ``(line_number, kind)`` where kind is one of:
        ``currency``, ``expense_justification``, or ``other``.
        """
        blob = self._step3_full_body_text()
        if not blob.strip():
            return []
        pattern = re.compile(r"Line\s+(\d+)\s+Error\s*-\s*", re.IGNORECASE)
        matches = list(pattern.finditer(blob))
        if not matches:
            return []
        out: list[tuple[int, str]] = []
        for i, m in enumerate(matches):
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(blob)
            chunk = blob[start:end]
            try:
                line_no = int(m.group(1))
            except ValueError:
                continue
            cl = chunk.lower()
            if self._step3_banner_is_currency_error(chunk):
                kind = "currency"
            elif "expense type" in cl or "justification" in cl:
                kind = "expense_justification"
            else:
                kind = "other"
            out.append((line_no, kind))
        return out

    def _step3_has_banner_errors(self) -> bool:
        return bool(self._scrape_step3_banner_errors())

    def _step3_go_to_first_table_page(self) -> None:
        """Navigate the Step 3 Business Expenses table back to page 1.

        Unlike ``expense_table_go_to_first_page_in_any_frame`` (which is
        Step 2-specific), this simply clicks 'Previous N' until it can't
        any more — works on any paginated Oracle table.
        """
        if not self.browser_page:
            return
        for _ in range(80):
            self._check_step3_internal_error()
            if not self.click_expense_table_pagination_previous_in_any_frame():
                break
            self._wait_for_oracle_page_stable(settle_ms=500)

    def _step3_navigate_to_line_number(
        self, line_no: int
    ) -> tuple[Frame | None, dict | None]:
        """Page through the Step 3 table until the row for *line_no* is
        visible, and return the frame and the current row snapshot.

        Use the current page if possible. Otherwise rewind to search all pages.
        """
        if not self.browser_page or line_no < 1:
            return None, None

        def find_visible() -> tuple[Frame | None, dict | None]:
            self._check_step3_internal_error()
            frame, rows = self._step3_visible_lines()
            matches = [row for row in rows if row["lineNo"] == line_no]
            if frame and len(matches) == 1:
                return frame, matches[0]
            return None, None

        frame, row = find_visible()
        if frame and row:
            return frame, row
        self._step3_go_to_first_table_page()
        self._wait_for_oracle_page_stable(settle_ms=500)

        max_pages = 60
        for _ in range(max_pages):
            frame, row = find_visible()
            if frame and row:
                return frame, row
            if not self._step3_table_can_advance():
                break

            if not self.click_expense_table_pagination_next_in_any_frame():
                break
            self._wait_for_oracle_page_stable(settle_ms=600)

        return None, None

    _STEP3_CLICK_DETAILS_JS = """
(row) => {
""" + _STEP3_CELL_READERS_JS + """
  const tr = verifiedRow(row);
  if (!tr) return false;
  const isVisible = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return st.visibility !== 'hidden' && st.display !== 'none' && r.width > 0 && r.height > 0;
  };
  const headerTexts = Array.from(tr.closest('table').rows[0].cells, heading);
  const detailsIdx = headerTexts.findIndex(
    txt => txt === 'details' || (txt.includes('detail') && !txt.includes('expense'))
  );
  if (detailsIdx < 0) return false;
  if (!isVisible(tr)) return false;
  try { tr.scrollIntoView({ block: 'center', inline: 'nearest' }); } catch(e) {}
  const cell = tr.cells[detailsIdx];
  if (!cell) return false;
  const clickables = cell.querySelectorAll('a, button, img[onclick], [role="button"], input[type="image"]');
  for (const el of clickables) {
    if (isVisible(el) && !el.closest(':disabled, [aria-disabled="true"]')) { el.click(); return true; }
  }
  return false;
}
"""

    _STEP3_SHIFT_DATE_JS = r"""
() => {
  const normalize = (value) => (value || '').replace(/\s+/g, ' ').trim();
  const monthMap = {
    jan: 0, feb: 1, mar: 2, apr: 3, may: 4, jun: 5, jul: 6, aug: 7, sep: 8, oct: 9, nov: 10, dec: 11,
  };
  const monthNames = [
    'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
  ];
  function shiftOracleDateString(s) {
    const t = (s || '').trim();
    const m = t.match(/^(\d{1,2})-([A-Za-z]{3})-(\d{4})$/);
    if (!m) return null;
    const mon = monthMap[m[2].toLowerCase()];
    if (mon === undefined) return null;
    const d = new Date(parseInt(m[3], 10), mon, parseInt(m[1], 10));
    if (isNaN(d.getTime())) return null;
    d.setDate(d.getDate() - 1);
    const day = String(d.getDate()).padStart(2, '0');
    return `${day}-${monthNames[d.getMonth()]}-${d.getFullYear()}`;
  }
  const inputs = Array.from(document.querySelectorAll('input[type="text"], input:not([type])'));
  for (const inp of inputs) {
    const val = normalize(inp.value);
    const shifted = shiftOracleDateString(val);
    if (!shifted) continue;
    const isVis = (() => {
      try { const st = window.getComputedStyle(inp); const r = inp.getBoundingClientRect();
        return st.visibility !== 'hidden' && st.display !== 'none' && r.width > 0; } catch(e) { return false; }
    })();
    if (!isVis) continue;
    inp.focus();
    inp.value = shifted;
    inp.dispatchEvent(new Event('input', { bubbles: true }));
    inp.dispatchEvent(new Event('change', { bubbles: true }));
    inp.dispatchEvent(new Event('blur', { bubbles: true }));
    return true;
  }
  return false;
}
"""

    _STEP3_CLICK_YES_OK_JS = """
() => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const visible = (el) => {
    if (!el || el.disabled) return false;
    const st = window.getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return st.visibility !== 'hidden' && st.display !== 'none' && r.width > 2 && r.height > 2;
  };
  const buttons = document.querySelectorAll(
    "button, a[href], input[type='button'], input[type='submit'], span[role='button']"
  );
  let okCandidate = null;
  for (const el of buttons) {
    const raw = norm(el.textContent || el.value || el.getAttribute('aria-label') || '');
    if (!raw) continue;
    if (raw === 'yes' && visible(el)) { el.click(); return true; }
    if (raw === 'ok' && visible(el)) okCandidate = el;
  }
  if (okCandidate) { okCandidate.click(); return true; }
  return false;
}
"""

    def _step3_click_return(self, timeout_s: float = 12.0) -> bool:
        """Click the 'Return' button on the detail form.

        Searches all frames for a visible, enabled button/link/input whose
        label is exactly 'Return'.  Falls back to pressing Enter if the
        button can't be located via roles (Oracle sometimes renders it as
        an <input> that Playwright role queries miss).
        """
        if not self.browser_page:
            return False
        import time as _t
        ret_re = re.compile(r"^\s*Return\s*$", re.IGNORECASE)
        deadline = _t.monotonic() + timeout_s
        while _t.monotonic() < deadline:
            for fr in self.browser_page.frames:
                try:
                    for role in ("button", "link"):
                        loc = fr.get_by_role(role, name=ret_re)
                        for i in range(loc.count()):
                            c = loc.nth(i)
                            try:
                                if c.is_visible() and c.is_enabled():
                                    c.click(timeout=5000)
                                    return True
                            except Exception:
                                continue
                except Exception:
                    continue
                try:
                    inputs = fr.locator("input[type='button'], input[type='submit']")
                    for i in range(inputs.count()):
                        c = inputs.nth(i)
                        val = (c.get_attribute("value") or "").strip()
                        if ret_re.match(val) and c.is_visible() and c.is_enabled():
                            c.click(timeout=5000)
                            return True
                except Exception:
                    continue
            self.browser_page.wait_for_timeout(250)
        return False

    def _step3_dismiss_dialog_after_return(self, timeout_s: float = 10.0) -> None:
        """After clicking Return on the detail form, Oracle may show an
        in-page confirmation dialog (Yes/OK).  Click it if it appears."""
        if not self.browser_page:
            return
        import time as _t
        deadline = _t.monotonic() + timeout_s
        while _t.monotonic() < deadline:
            for fr in self.browser_page.frames:
                try:
                    if fr.evaluate(self._STEP3_CLICK_YES_OK_JS):
                        self.browser_page.wait_for_timeout(350)
                        return
                except Exception:
                    continue
                try:
                    yes_re = re.compile(r"^\s*[Yy]es\s*$")
                    ok_re = re.compile(r"^\s*OK\s*$", re.IGNORECASE)
                    for role in ("button", "link"):
                        loc = fr.get_by_role(role, name=yes_re)
                        if loc.count() > 0 and loc.first.is_visible():
                            loc.first.click(timeout=2000)
                            self.browser_page.wait_for_timeout(350)
                            return
                        loc = fr.get_by_role(role, name=ok_re)
                        if loc.count() > 0 and loc.first.is_visible():
                            loc.first.click(timeout=2000)
                            self.browser_page.wait_for_timeout(350)
                            return
                except Exception:
                    continue
            if not self._wizard_any_frame_on_step(3):
                return
            blob = self._step3_full_body_text().lower()
            if "business expenses" in blob and "return" not in blob:
                return
            self.browser_page.wait_for_timeout(300)

    def _step3_fix_currency_line_via_details(self, frame: Frame, row: dict) -> bool:
        """Open Details for a row, shift the date -1 day, click Return,
        and accept any confirmation dialog."""
        if not self.browser_page:
            return False

        def on_dialog(dialog):
            try:
                dialog.accept()
            except Exception:
                pass

        self.browser_page.on("dialog", on_dialog)
        try:
            return self._step3_fix_currency_line_via_details_inner(
                frame, row
            )
        finally:
            try:
                self.browser_page.remove_listener("dialog", on_dialog)
            except Exception:
                pass

    def _step3_fix_currency_line_via_details_inner(self, frame: Frame, row: dict) -> bool:
        assert self.browser_page is not None
        try:
            clicked = frame.evaluate(self._STEP3_CLICK_DETAILS_JS, row)
        except Exception:
            return False
        if not clicked:
            return False
        self._wait_for_oracle_page_stable(timeout_s=15.0)

        import time as _time
        deadline = _time.monotonic() + 15
        detail_ready = False
        while _time.monotonic() < deadline:
            for fr in self.browser_page.frames:
                try:
                    blob = fr.evaluate(
                        "() => (document.body && document.body.innerText) || ''"
                    )
                    if blob and "Return" in blob and "Start Date" in blob:
                        detail_ready = True
                        break
                except Exception:
                    continue
            if detail_ready:
                break
            self.browser_page.wait_for_timeout(300)

        if not detail_ready:
            self._step3_return_to_table()
            return False

        shifted = False
        for fr in self.browser_page.frames:
            try:
                if fr.evaluate(self._STEP3_SHIFT_DATE_JS):
                    shifted = True
                    break
            except Exception:
                continue

        self.browser_page.wait_for_timeout(500)
        self._step3_return_to_table()
        return shifted

    def _step3_fix_banner_errors(
        self, assignments: dict[int, SubmissionLine], applied: dict[str, dict[str, str]],
    ) -> int:
        """Parse Step 3 banner errors and fix them in order.

        For ``expense_justification`` errors: navigate to the line, set
        the expense type dropdown and justification field.
        For ``currency`` errors: open the line Details form, shift the
        date -1 day, and Return.

        Returns the number of errors successfully fixed.
        """
        if not self.browser_page:
            return 0

        fixed_total = 0
        fail_streak = 0
        max_rounds = 40

        for _ in range(max_rounds):
            self._check_step3_internal_error()
            errs = self._scrape_step3_banner_errors()
            if not errs:
                return fixed_total

            line_no, kind = errs[0]
            self.set_status(f"Step 3: fixing error on line {line_no} ({kind})…")

            frame, row = self._step3_navigate_to_line_number(line_no)
            if not frame or not row:
                raise RuntimeError(
                    f"Could not locate Oracle line {line_no} to resolve its validation error. "
                    "Check that line in Credit Card Expenses before retrying."
                )

            fixed = False
            if kind == "currency":
                fixed = self._step3_fix_currency_line_via_details(
                    frame, row
                )
            else:
                line = assignments.get(line_no)
                row_frame, rows = self._step3_visible_lines()
                row = next((candidate for candidate in rows if candidate["lineNo"] == line_no), None)
                if not line or not row_frame or not row:
                    raise RuntimeError(f"No verified transaction was found for Oracle line {line_no}.")
                applied[line.line_id] = self._apply_step3_card_details(row_frame, row, line)
                fixed = True

            if fixed:
                fixed_total += 1
                fail_streak = 0
            else:
                fail_streak += 1
                if fail_streak >= 4:
                    self.set_status(
                        "Step 3: too many consecutive fix failures — stopping."
                    )
                    break

            if not self.click_save_button_wizard_in_any_frame(wizard_step=3, allow_unscoped=False):
                raise RuntimeError("Could not save the correction in Credit Card Expenses.")
            self._wait_for_oracle_page_stable()

        return fixed_total

    def _step3_advance_with_error_recovery(
        self, assignments: dict[int, SubmissionLine], applied: dict[str, dict[str, str]],
    ) -> None:
        """Save, click Next on Step 3, and handle validation errors.

        If Oracle shows banner errors (missing expense type / justification
        or currency date mismatch), this method parses them, fixes the
        offending rows, saves, and retries Next — up to a reasonable limit.
        """
        assert self.browser_page is not None

        max_rounds = 15
        for round_idx in range(max_rounds):
            self._check_step3_internal_error()
            if self._scrape_wizard_step() != 3:
                raise RuntimeError("Return to Credit Card Expenses in Oracle before trying again.")
            self.set_status("Step 3: saving Credit Card Expenses…")
            if not self.click_save_button_wizard_in_any_frame(wizard_step=3, allow_unscoped=False):
                raise RuntimeError("Could not click Save on Credit Card Expenses.")
            self._wait_for_oracle_page_stable()
            self._check_step3_internal_error()
            if self._scrape_wizard_step() != 3:
                raise RuntimeError(
                    "Oracle left Credit Card Expenses after Save. "
                    "Reopen the saved draft in Oracle and return to Credit Card Expenses."
                )

            self.set_status("Step 3: opening Cash and Other Expenses…")
            if self.wait_for_wizard_next_enabled_and_click(
                self._STEP_ADVANCE_TIMEOUT_MS, wizard_step=3,
            ):
                self._wait_for_oracle_page_stable()
                self._check_step3_internal_error()

            if self._scrape_wizard_step() == 4:
                return

            errs = self._scrape_step3_banner_errors()
            if not errs:
                errors = self._oracle_validation_errors()
                if errors:
                    raise RuntimeError("; ".join(errors))
                raise RuntimeError("Could not advance from Step 3 to Step 4.")

            kinds = set(k for _, k in errs)
            self.set_status(
                f"Step 3: {len(errs)} validation error(s) "
                f"({', '.join(sorted(kinds))}). Fixing…"
            )

            n_fixed = self._step3_fix_banner_errors(assignments, applied)
            self.set_status(
                f"Step 3: fixed {n_fixed} error(s), retrying advance "
                f"(round {round_idx + 2}/{max_rounds})…"
            )
            if n_fixed == 0:
                raise RuntimeError(
                    f"Step 3: {len(errs)} validation error(s) remain but "
                    f"none could be auto-fixed. Check the browser."
                )

        raise RuntimeError(
            "Step 3: gave up after too many validation retries."
        )

    # ------------------------------------------------------------------
    # Step 6 — receipt attachments
    # ------------------------------------------------------------------

    _EXTRACT_STEP6_ROWS_JS = """
() => {
    const clean = (v) => (v || '').replace(/\s+/g, ' ').trim();
    const norm = (v) => clean(v).toLowerCase();
    const readAttachmentState = (cell) => {
        if (!cell) return { hasExistingAttachment: false, attachmentCount: 0, attachmentText: '' };
        const text = clean(cell.innerText || cell.textContent || '');
        const blob = norm(text);
        let count = 0;
        // A filename in the cell text means a real attachment is present.
        if (blob.includes('.pdf') || blob.includes('.png') || blob.includes('.jpg') ||
            blob.includes('.jpeg') || blob.includes('.gif') || blob.includes('.tif') ||
            blob.includes('.tiff') || blob.includes('.doc') || blob.includes('.docx') ||
            blob.includes('.xls') || blob.includes('.xlsx') || blob.includes('.heic')) {
            count = Math.max(count, 1);
        }
        // "N attachments" / "N files" style text.
        const explicitCount = blob.match(/(\\d+)\\s*(?:attachment|file|document|receipt)s?\\b/i);
        if (explicitCount) count = Math.max(count, Number(explicitCount[1]) || 0);
        // A numeric badge (e.g. a "1" shown next to a paperclip).
        const numericBadges = Array.from(cell.querySelectorAll('span, font, b, strong'))
            .map(el => clean(el.innerText || el.textContent || ''))
            .filter(t => /^\\d+$/.test(t))
            .map(t => Number(t))
            .filter(n => n > 0);
        if (numericBadges.length) count = Math.max(count, ...numericBadges);
        // Existing-attachment actions present in the cell text.
        if (blob.includes('view attachment') || blob.includes('update attachment') ||
            blob.includes('delete attachment') || blob.includes('manage attachment')) {
            count = Math.max(count, 1);
        }
        // Image indicators. CRITICAL: the green "Add Attachment" button
        // (src add_attach.png / alt "Add Attachment") means there is NO
        // attachment yet — it must never be counted. Only treat a paperclip
        // or an existing-attachment image (without "add") as a real one.
        const imgs = Array.from(cell.querySelectorAll('img'));
        for (const img of imgs) {
            const combined = norm([
                img.getAttribute('src') || '',
                img.getAttribute('alt') || '',
                img.getAttribute('title') || '',
            ].join(' '));
            if (!combined) continue;
            if (combined.includes('add') || combined.includes('spacer') || combined.includes('/t.gif')) continue;
            if (combined.includes('paperclip') || combined.includes('attachment') ||
                combined.includes('attached') || combined.includes('paper_clip')) {
                count = Math.max(count, 1);
            }
        }
        return { hasExistingAttachment: count > 0, attachmentCount: count, attachmentText: text };
    };
  const tables = Array.from(document.querySelectorAll('table'));
  let best = null;
  let bestScore = -1;
  tables.forEach((table, tableIndex) => {
    const rows = Array.from(table.rows || []);
    if (rows.length < 2) return;
    for (let hIdx = 0; hIdx < Math.min(rows.length, 3); hIdx++) {
      const hr = rows[hIdx];
      const hc = Array.from(hr.cells || []).map(c => norm(c.textContent || ''));
      if (hc.length < 3) continue;
      const di = hc.findIndex(t => t === 'date' || (t.startsWith('date') && !t.includes('expense')));
      let rai = hc.findIndex(t =>
        (t.includes('receipt') && (t.includes('amount') || t.includes('amt'))) || t === 'receipt amount'
      );
      if (rai < 0) rai = hc.findIndex(t => t.includes('amount') && !t.includes('reimbursable'));
      const mi = hc.findIndex(t => t.includes('merchant'));
      const ai = hc.findIndex(t => t.includes('attachment'));
      const score = (di >= 0 ? 2 : 0) + (rai >= 0 ? 5 : 0) + (mi >= 0 ? 4 : 0) + (ai >= 0 ? 3 : 0);
      if (score > bestScore) {
        bestScore = score;
        best = { table, tableIndex, headerRowIndex: hIdx, di, rai, mi, ai };
      }
    }
  });
  if (!best || best.mi < 0 || best.di < 0) return [];
  const { table, tableIndex, headerRowIndex, di, rai, mi, ai } = best;
  const bodyRows = Array.from(table.rows || []).slice(headerRowIndex + 1);
  const out = [];
  bodyRows.forEach((tr, idx) => {
    const bodyRowIndex = headerRowIndex + 1 + idx;
    const cells = Array.from(tr.cells || []);
    if (cells.length <= mi) return;
    const date = di < cells.length ? clean(cells[di].innerText || cells[di].textContent) : '';
    const receiptAmt = (rai >= 0 && rai < cells.length) ? clean(cells[rai].innerText || cells[rai].textContent) : '';
    const merchant = clean(cells[mi].innerText || cells[mi].textContent);
        let attachmentState = { hasExistingAttachment: false, attachmentCount: 0, attachmentText: '' };
    if (ai >= 0 && ai < cells.length) {
            attachmentState = readAttachmentState(cells[ai]);
    }
    if (norm(merchant).includes('merchant name')) return;
    if (!merchant) return;
        out.push({
            tableIndex,
            bodyRowIndex,
            date,
            receiptAmount: receiptAmt,
            merchant,
            hasExistingAttachment: attachmentState.hasExistingAttachment,
            attachmentCount: attachmentState.attachmentCount,
            attachmentText: attachmentState.attachmentText,
        });
  });
  return out;
}
"""

    _CLICK_ATTACH_PLUS_JS = """
([tableIndex, bodyRowIndex]) => {
  const norm = (v) => String(v || '').trim().toLowerCase();
  const isVisible = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return st.visibility !== 'hidden' && st.display !== 'none' && r.width > 1 && r.height > 1;
  };
  const tables = Array.from(document.querySelectorAll('table'));
  if (tableIndex >= tables.length) return false;
  const table = tables[tableIndex];
  if (bodyRowIndex >= table.rows.length) return false;
  const tr = table.rows[bodyRowIndex];
  try { tr.scrollIntoView({ block: 'center', inline: 'nearest' }); } catch (e) {}
  let attIdx = -1;
  for (let h = 0; h < Math.min(table.rows.length, 3); h++) {
    const hc = Array.from(table.rows[h].cells || []).map(c => norm(c.textContent || ''));
    const idx = hc.findIndex(t => t.includes('attachment'));
    if (idx >= 0) { attIdx = idx; break; }
  }
  if (attIdx >= 0 && attIdx < tr.cells.length) {
    const cell = tr.cells[attIdx];
    const clickables = cell.querySelectorAll('a, button, img, [role="button"], input[type="image"]');
    for (const el of clickables) {
      if (isVisible(el)) { el.click(); return true; }
    }
  }
  const imgs = tr.querySelectorAll('img');
  for (const img of imgs) {
    const blob = norm([img.getAttribute('alt') || '', img.getAttribute('title') || '',
      img.getAttribute('src') || ''].join(' '));
    if ((blob.includes('add') || blob.includes('attach') || blob.includes('plus') || blob.includes('new'))
        && isVisible(img)) { img.click(); return true; }
  }
  return false;
}
"""

    def _stage_attachment_file(self, line_id: str, source: Path) -> Path | None:
        staging_dir = APP_DIR / "staged-uploads"
        staging_dir.mkdir(parents=True, exist_ok=True)
        dest = staging_dir / f"{line_id}_{source.name}"
        if source.suffix.lower() in HTML_RECEIPT_EXTENSIONS:
            dest = dest.with_suffix(".pdf")
            dest.write_bytes(PDF_RENDERER.submit(render_html_receipt_pdf, source).result())
            return dest
        try:
            shutil.copy2(str(source), str(dest))
            return dest if dest.is_file() else None
        except Exception:
            return None

    def _wait_for_add_attachment_modal(self, timeout_s: float = 8.0) -> bool:
        if not self.browser_page:
            return False
        import time
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            for frame in self.browser_page.frames:
                try:
                    blob = frame.evaluate(
                        "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                    )
                    if blob and ("Add Attachment" in blob or "Choose File" in blob or "Browse" in blob):
                        return True
                except Exception:
                    continue
            self.browser_page.wait_for_timeout(200)
        return False

    _SELECT_CATEGORY_JS = """
(label) => {
  const norm = (v) => (v || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const want = norm(label);
  for (const sel of document.querySelectorAll('select')) {
    const id = (sel.id || sel.name || '').toLowerCase();
    const prev = sel.previousElementSibling || sel.closest('td')?.previousElementSibling;
    const ctx = norm(
      [id, prev ? prev.textContent : '', sel.getAttribute('title') || ''].join(' ')
    );
    if (!ctx.includes('categ')) continue;
    for (const opt of sel.options) {
      if (norm(opt.textContent) === want || norm(opt.value) === want) {
        sel.value = opt.value;
        sel.dispatchEvent(new Event('change', { bubbles: true }));
        return true;
      }
    }
    for (const opt of sel.options) {
      if (norm(opt.textContent).includes(want) || want.includes(norm(opt.textContent))) {
        sel.value = opt.value;
        sel.dispatchEvent(new Event('change', { bubbles: true }));
        return true;
      }
    }
  }
  return false;
}
"""

    def _complete_attachment_upload(self, file_path: Path) -> bool:
        if not self.browser_page or not file_path.is_file():
            return False
        for frame in self.browser_page.frames:
            try:
                file_input = frame.locator('input[type="file"]')
                if file_input.count() > 0:
                    file_input.first.set_input_files(str(file_path))
                    self.browser_page.wait_for_timeout(500)

                    try:
                        frame.evaluate(self._SELECT_CATEGORY_JS, "Receipts")
                        self.browser_page.wait_for_timeout(300)
                    except Exception:
                        pass

                    for btn_text in ("Apply", "OK", "Add", "Upload", "Submit", "Save"):
                        btn = frame.get_by_role("button", name=re.compile(btn_text, re.IGNORECASE))
                        if btn.count() > 0:
                            try:
                                if btn.first.is_visible():
                                    btn.first.click(timeout=8000)
                                    self.browser_page.wait_for_timeout(800)
                                    return True
                            except Exception:
                                continue
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _fuzzy_merchant_match(key: str, merchant: str) -> bool:
        """Loose merchant comparison: substring or word-overlap."""
        if key in merchant or merchant in key:
            return True
        key_words = set(re.sub(r"[^a-z0-9 ]", "", key).split())
        merch_words = set(re.sub(r"[^a-z0-9 ]", "", merchant).split())
        if key_words and merch_words:
            overlap = key_words & merch_words
            if len(overlap) >= max(1, min(len(key_words), len(merch_words)) // 2):
                return True
        return False

    @staticmethod
    def _normalize_amount(raw: str) -> str:
        """Strip currency codes and whitespace, keep digits/dot/comma."""
        return re.sub(r"[^0-9.,]", "", raw).strip().rstrip(".")

    def _attach_receipts_step6(self, lines: list[SubmissionLine]) -> int:
        if not self.browser_page:
            raise RuntimeError("Browser page not available.")

        @dataclass
        class _ReceiptEntry:
            line_id: str
            merchant: str
            date: str
            amount: str
            path: Path
            used: bool = False

        receipt_pool: list[_ReceiptEntry] = []
        skipped_missing = 0
        skipped_no_path = 0
        skipped_not_found = 0
        for ln in lines:
            if ln.receipt_missing:
                skipped_missing += 1
                continue
            if not ln.receipt_path:
                skipped_no_path += 1
                continue
            p = Path(ln.receipt_path).expanduser()
            if not p.is_file():
                skipped_not_found += 1
                continue
            receipt_pool.append(_ReceiptEntry(
                line_id=ln.line_id,
                merchant=ln.merchant_name.lower().strip(),
                date=ln.transaction_date.strip(),
                amount=self._normalize_amount(ln.amount),
                path=p,
            ))

        diag_parts = [f"{len(receipt_pool)} receipt(s) ready"]
        if skipped_no_path:
            diag_parts.append(f"{skipped_no_path} with no receipt path")
        if skipped_missing:
            diag_parts.append(f"{skipped_missing} marked missing")
        if skipped_not_found:
            diag_parts.append(f"{skipped_not_found} file(s) not found on disk")
        self.set_status(f"Step 6: {', '.join(diag_parts)}.")

        if not receipt_pool:
            return 0

        self.set_status("Step 6: waiting for expense table to render…")

        def _extract_step6_rows_with_frame(wait_timeout_s: float = 0.0) -> tuple[Frame | None, list[dict]]:
            import time as _time

            deadline = _time.monotonic() + max(0.0, float(wait_timeout_s))
            while True:
                best_rows: list[dict] = []
                best_frame: Frame | None = None
                for frame in self.browser_page.frames:
                    try:
                        rows = frame.evaluate(self._EXTRACT_STEP6_ROWS_JS)
                    except Exception:
                        continue
                    if isinstance(rows, list) and len(rows) > len(best_rows):
                        best_rows = rows
                        best_frame = frame
                if best_rows or _time.monotonic() >= deadline:
                    return best_frame, best_rows
                self.browser_page.wait_for_timeout(400)

        frame0, rows0 = _extract_step6_rows_with_frame(wait_timeout_s=30.0)
        if not rows0 or not frame0:
            if self._on_recovery:
                raise RuntimeError("Could not find the Oracle expense lines table for attachments.")
            self.set_status("Step 6: could not find expense lines table — skipping attachments.")
            return 0

        row_merchants = [r.get("merchant", "") for r in rows0]
        self.set_status(
            f"Step 6: found {len(rows0)} row(s). "
            f"Table merchants: {row_merchants[:5]}{'…' if len(row_merchants) > 5 else ''}"
        )

        def _norm_text(raw: str) -> str:
            return re.sub(r"\s+", " ", str(raw or "")).strip().lower()

        def _norm_date(raw: str) -> str:
            return _norm_text(raw)

        # Visual rows we have already uploaded to, keyed by (tableIndex, bodyRowIndex).
        # Guards against re-targeting the same line even if Oracle's post-upload
        # attachment indicator is briefly ambiguous.
        attached_row_keys: set[str] = set()

        def _row_key(row: dict) -> str:
            return f"{row.get('tableIndex')}:{row.get('bodyRowIndex')}"

        def _pick_target_row(rows: list[dict], entry: _ReceiptEntry) -> dict | None:
            best: dict | None = None
            best_score = -1
            for row in rows:
                if row.get("hasExistingAttachment"):
                    continue
                if _row_key(row) in attached_row_keys:
                    continue
                row_merchant = _norm_text(row.get("merchant", ""))
                if not row_merchant:
                    continue

                score = 0
                if row_merchant == entry.merchant:
                    score += 100
                elif self._fuzzy_merchant_match(entry.merchant, row_merchant):
                    score += 60
                else:
                    continue

                row_amount = self._normalize_amount(str(row.get("receiptAmount", "")))
                if entry.amount and row_amount:
                    if entry.amount != row_amount:
                        continue
                    score += 40

                row_date = _norm_date(row.get("date", ""))
                entry_date = _norm_date(entry.date)
                if row_date and entry_date and row_date == entry_date:
                    score += 10

                if score > best_score:
                    best_score = score
                    best = row
            return best

        def _count_attached_matches(rows: list[dict], entry: _ReceiptEntry) -> int:
            count = 0
            for row in rows:
                if not row.get("hasExistingAttachment"):
                    continue
                row_merchant = _norm_text(row.get("merchant", ""))
                if row_merchant != entry.merchant and not self._fuzzy_merchant_match(entry.merchant, row_merchant):
                    continue
                row_amount = self._normalize_amount(str(row.get("receiptAmount", "")))
                if entry.amount and row_amount and entry.amount != row_amount:
                    continue
                # A second file on the first charge cannot confirm a second charge.
                count += 1
            return count

        def _attachment_confirmed(rows: list[dict], target: dict, entry: _ReceiptEntry, before: int) -> bool:
            # Oracle can redraw or reorder the table. Count distinct attached
            # rows, never a previously attached row with the same merchant and amount.
            if _count_attached_matches(rows, entry) > before:
                return True
            # When the first row loses its text on refresh, its attachment
            # indicator can still verify the upload at the original position.
            return before == 0 and any(
                row.get("hasExistingAttachment") and _row_key(row) == _row_key(target) for row in rows
            )

        attached = 0

        def _attach_one_on_current_page() -> str:
            """Attach the first unused receipt that matches a visible row.

            Returns one of: 'progress' (an attach was attempted — re-scan),
            'none' (no unused receipt matches a row on this page), or
            'unavailable' (the table could not be read).
            """
            nonlocal attached

            target_frame, current_rows = _extract_step6_rows_with_frame(wait_timeout_s=2.0)
            if not target_frame or not current_rows:
                return "unavailable"

            for entry in receipt_pool:
                if entry.used:
                    continue
                row = _pick_target_row(current_rows, entry)
                if not row:
                    continue

                # A matching row exists on this page — attempt exactly one
                # attach, then let the caller re-scan (the page may re-render
                # or reset to the first page after Oracle's partial refresh).
                pre_attach_count = _count_attached_matches(current_rows, entry)
                try:
                    staged = self._stage_attachment_file(f"s6_{attached}", entry.path)
                    if not staged:
                        raise RuntimeError("Could not prepare the receipt file for upload.")
                    self.set_status(f"Step 6: clicking attach for '{entry.merchant}'…")
                    clicked = target_frame.evaluate(
                        self._CLICK_ATTACH_PLUS_JS,
                        [row["tableIndex"], row["bodyRowIndex"]],
                    )
                    if not clicked:
                        raise RuntimeError("Could not click the attach icon.")
                    # Never target this visual row again, regardless of how the
                    # post-upload indicator renders.
                    attached_row_keys.add(_row_key(row))
                    self._wait_for_oracle_page_stable(timeout_s=12.0, settle_ms=600)

                    if not self._wait_for_add_attachment_modal(timeout_s=15.0):
                        raise RuntimeError("The add attachment dialog did not open.")

                    if self._complete_attachment_upload(staged):
                        self._wait_for_oracle_page_stable(settle_ms=600)
                        _, post_rows = _extract_step6_rows_with_frame(wait_timeout_s=2.0)
                        if _attachment_confirmed(post_rows, row, entry, pre_attach_count):
                            attached += 1
                            entry.used = True
                            self.set_status(
                                f"Step 6: attached receipt for '{entry.merchant}' "
                                f"({attached}/{len(receipt_pool)})"
                            )
                        else:
                            raise RuntimeError(f"Could not verify the upload for line {entry.line_id}.")
                    else:
                        raise RuntimeError("Oracle did not confirm the receipt upload.")
                except Exception as exc:
                    if self._on_recovery:
                        def verify_manual_attachment() -> None:
                            _, visible = _extract_step6_rows_with_frame(wait_timeout_s=2.0)
                            if not _attachment_confirmed(visible, row, entry, pre_attach_count):
                                raise RuntimeError(
                                    "Finish attaching the receipt in Chromium and return to the expense row "
                                    "before retrying. The app will not upload a possible duplicate."
                                )

                        self._request_recovery(
                            f"Attachments: {entry.merchant}",
                            RuntimeError(f"{exc} Verify or finish attaching this receipt in Chromium before retrying."),
                        )
                        self._oracle_checkpoint("Verify receipt in Oracle", verify_manual_attachment)
                        attached += 1
                    else:
                        self.set_status(f"Step 6: error attaching '{entry.merchant}': {exc}")
                    entry.used = True
                return "progress"

            return "none"

        # Rewind to the first page so attachments start from the top, then
        # work forward through every page of the (possibly paginated) table.
        try:
            self._step3_go_to_first_table_page()
            self._wait_for_oracle_page_stable(settle_ms=500)
        except Exception:
            pass

        max_visits = 4 * len(receipt_pool) + 40
        for _ in range(max_visits):
            if all(e.used for e in receipt_pool):
                break

            outcome = _attach_one_on_current_page()
            if outcome == "progress":
                continue
            if outcome == "unavailable":
                if self._on_recovery:
                    raise RuntimeError("Oracle expense table became unavailable while attaching receipts.")
                self.set_status("Step 6: table became unavailable while attaching receipts.")
                break

            # Nothing left to attach on this page — advance if there is one.
            if not self._has_next_n_pagination_link():
                break
            self.set_status("Step 6: advancing to next page of expense lines…")
            if not self.click_expense_table_pagination_next_in_any_frame():
                if self._on_recovery:
                    raise RuntimeError("Could not advance to the next page of Oracle expense lines.")
                break
            # Row keys are per-page (bodyRowIndex repeats across pages), so
            # forget them when the visible page changes.
            attached_row_keys.clear()
            self._wait_for_oracle_page_stable(settle_ms=600)

        unattached = [e for e in receipt_pool if not e.used]
        if unattached:
            sample = ", ".join(e.merchant for e in unattached[:5])
            self.set_status(
                f"Step 6: {len(unattached)} receipt(s) could not be matched to a table row "
                f"(e.g. {sample}{'…' if len(unattached) > 5 else ''})."
            )

        return attached

    # ------------------------------------------------------------------
    # Wizard step detection & waits
    # ------------------------------------------------------------------

    def _detect_wizard_step(self) -> int | None:
        """Detect which wizard step (1-6) the browser is currently on."""
        if not self.browser_page:
            return None
        for step in range(1, 7):
            if self._wizard_any_frame_on_step(step):
                return step
        return None

    def _wait_for_step3_business_expenses(self, timeout_ms: int = 120_000) -> None:
        if not self.browser_page:
            raise RuntimeError("Browser page not available.")
        import time
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            if self._wizard_any_frame_on_step(3):
                self.browser_page.wait_for_timeout(500)
                return
            self.browser_page.wait_for_timeout(300)
        raise RuntimeError("Timeout waiting for Business Expenses (Step 3) to load.")

    def _wait_for_step6_attachments(self, timeout_ms: int = 120_000) -> None:
        if not self.browser_page:
            raise RuntimeError("Browser page not available.")
        import time
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            if self._wizard_any_frame_on_step(6):
                self.browser_page.wait_for_timeout(500)
                return
            for frame in self.browser_page.frames:
                try:
                    blob = frame.evaluate(
                        "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
                    )
                    if blob and "Attachment" in blob and ("Receipt Amount" in blob or "Merchant" in blob):
                        self.browser_page.wait_for_timeout(500)
                        return
                except Exception:
                    continue
            self.browser_page.wait_for_timeout(300)
        raise RuntimeError("Timeout waiting for Attachments (Step 6) to load.")

    # ------------------------------------------------------------------
    # Wizard step execution (extracted for self-recovery)
    # ------------------------------------------------------------------

    def _execute_wizard_steps(
        self,
        start_from_step: int,
        purpose: str,
        payload: SubmissionPayload,
        summary: dict[str, Any],
    ) -> None:
        """Prepare wizard Steps 1–6 for the user to review.

        Starts from *start_from_step* (0 or 1 = Step 1, 2 = Step 2, etc.)
        and advances through the remaining steps.  Raises on failure so the
        caller can retry from the detected step.
        """
        assert self.browser_page is not None
        manual_ids = {line.id for line in payload.manual_lines}
        if start_from_step > 4 and not manual_ids.issubset(summary.get("manual_expenses", {}).get("entered", [])):
            raise RuntimeError(
                "The cash and mileage expenses have not been verified. "
                "Return to Cash and Other Expenses in Oracle, then try again."
            )

        # --- Step 1: General Information ---
        if start_from_step <= 1:
            self.set_status("Waiting for General Information (Step 1)…")
            self.wait_for_step1_general_information_ready()
            self._wait_for_oracle_page_stable()

            if not summary.get("is_update"):
                self.set_status("Selecting Travel template…")
                if not self.select_travel_template_in_any_frame():
                    raise RuntimeError(
                        "Could not find template dropdown or Travel option."
                    )
                self._wait_for_oracle_page_stable(settle_ms=500)

                payload.report_name = self._set_oracle_purpose(
                    purpose, resuming=bool(summary.get("resumed_from_step")),
                )
                self.browser_page.wait_for_timeout(800)

                self._set_oracle_approver(payload.approver)
            self._oracle_checkpoint(
                "General Information: save and continue",
                lambda: self._save_and_advance_step1(allow_manual_only=True)
                if payload.manual_only else self._save_and_advance_step1(),
            )

        # --- Step 2: Select credit card transactions ---
        verified_no_cards = False
        if start_from_step <= 2 and (not payload.manual_only or self._scrape_wizard_step() not in (3, 4)):
            self.set_status("Waiting for Credit Card Transactions (Step 2)…")
            self._select_step2(payload, summary)
            verified_no_cards = payload.manual_only
            self.browser_page.wait_for_timeout(400)

            def advance_to_business_expenses() -> None:
                if self._wizard_any_frame_on_step(3):
                    return
                if payload.manual_only and self._scrape_wizard_step() == 4:
                    return
                self.set_status("Clicking Next to Step 3…")
                if not self.wait_for_wizard_next_enabled_and_click(
                    self._STEP_ADVANCE_TIMEOUT_MS, wizard_step=2,
                ):
                    raise RuntimeError("Could not advance from Step 2 to Step 3.")
                if self._on_recovery:
                    self._wait_for_oracle_page_stable()
                    self._check_oracle_validation()
                    if not payload.manual_only:
                        self._wait_for_step3_business_expenses(timeout_ms=20_000)

            self._oracle_checkpoint("Credit Card Transactions: continue", advance_to_business_expenses)

        # --- Step 3: Expense types ---
        if start_from_step <= 3 and payload.manual_only:
            def open_manual_expenses() -> None:
                self._wait_for_oracle_page_stable()
                step = self._scrape_wizard_step()
                if step == 4:
                    return
                if step != 3:
                    raise RuntimeError("Oracle did not open Credit Card Expenses or Cash and Other Expenses.")
                self._check_step3_internal_error()
                if not verified_no_cards:
                    raise RuntimeError("Return to Step 2 in Oracle and resume so the empty card selection can be verified.")
                if self._step3_visible_lines()[1] or self._step3_table_can_advance():
                    raise RuntimeError("Oracle still shows card charges on this draft. No cash or mileage was entered.")
                if not self.wait_for_wizard_next_enabled_and_click(self._STEP_ADVANCE_TIMEOUT_MS, wizard_step=3):
                    raise RuntimeError("Could not move from Credit Card Expenses to Cash and Other Expenses.")
                self._wait_for_oracle_page_stable()
                self._check_oracle_validation()
                if self._scrape_wizard_step() != 4:
                    raise RuntimeError("Oracle did not open Cash and Other Expenses.")

            self._oracle_checkpoint("Open Cash and Other Expenses", open_manual_expenses)
        elif start_from_step <= 3:
            self.set_status("Waiting for Business Expenses (Step 3)…")
            self._wait_for_step3_business_expenses()
            self._wait_for_oracle_page_stable()
            self._check_step3_internal_error()

            assignments, applied = self._apply_expense_types_step3(payload.lines)
            summary["expense_types_set"] = len(applied)
            summary["card_expense_details"] = applied
            self.set_status(f"Step 3: assigned {len(applied)} expense type(s).")

            n_missing = self._oracle_checkpoint(
                "Credit Card Expenses: mark missing receipts",
                lambda: self._step3_mark_receipt_missing_lines(assignments),
            )
            summary["receipt_missing_marked"] = n_missing
            if n_missing:
                self.set_status(
                    f"Step 3: marked {n_missing} line(s) as receipt missing."
                )

            # Advance 3 → 4 with validation error recovery
            def advance_to_cash_expenses() -> None:
                if self._scrape_wizard_step() == 4:
                    return
                self._step3_advance_with_error_recovery(assignments, applied)
                self._wait_for_oracle_page_stable()

            self._oracle_checkpoint("Business Expenses: continue", advance_to_cash_expenses)

        # --- Step 4 → 5 transition ---
        if start_from_step <= 4:
            self._wait_for_oracle_page_stable()
            if payload.manual_lines:
                self.set_status("Entering and verifying cash and mileage for this Oracle report…")
                manual_entry = OracleManualEntry(
                    self.browser_page,
                    settle=self._wait_for_oracle_page_stable,
                    save=lambda: self.click_save_button_wizard_in_any_frame(wizard_step=4, allow_unscoped=False),
                    status=self.set_status,
                )
                manual_result = manual_entry.enter(payload.manual_lines)
                summary["manual_expenses"] = manual_result
                missing = manual_ids.difference(manual_result["entered"])
                if missing:
                    details = "\n".join(manual_result["warnings"])
                    raise RuntimeError(
                        f"Oracle could not verify {len(missing)} cash or mileage expense(s). "
                        "Review Cash and Other Expenses before retrying."
                        + (f"\n{details}" if details else "")
                    )
                cash_count = sum(line.kind == "cash" for line in payload.manual_lines)
                self.set_status(
                    f"Oracle verified {cash_count} cash and {len(payload.manual_lines) - cash_count} mileage expense(s)."
                )
            self.set_status("Clicking Next through Step 5…")
            advanced = self.wait_for_wizard_next_enabled_and_click(
                self._STEP_ADVANCE_TIMEOUT_MS, wizard_step=4,
            )
            if payload.manual_lines:
                self._wait_for_oracle_page_stable()
                actual_step = self._detect_wizard_step()
                if actual_step not in (5, 6):
                    reason = "; ".join(self._oracle_validation_errors())
                    raise RuntimeError(
                        "Oracle did not advance past Cash and Other Expenses. "
                        "Review the saved entries and any errors in Oracle before retrying."
                        + (f"\n{reason}" if reason else "")
                    )
                if actual_step == 6:
                    start_from_step = 6
            elif not advanced:
                raise RuntimeError("Could not advance from Step 4 to Step 5.")
            self._wait_for_oracle_page_stable()

        # --- Step 5 → 6 transition ---
        if start_from_step <= 5:
            self._wait_for_oracle_page_stable()
            self.set_status("Clicking Next past Step 5…")
            if not self.wait_for_wizard_next_enabled_and_click(
                self._STEP_ADVANCE_TIMEOUT_MS, wizard_step=5,
            ):
                raise RuntimeError(
                    "Could not advance from Step 5 to Step 6."
                )
            self._wait_for_oracle_page_stable()

        # --- Step 6: Attachments ---
        self.set_status("Waiting for Attachments (Step 6)…")
        self._wait_for_step6_attachments()
        self._wait_for_oracle_page_stable()

        n_attached = self._attach_receipts_step6(payload.lines)
        summary["receipts_attached"] = n_attached
        self.set_status(f"Step 6: attached {n_attached} receipt(s).")
        if self._on_recovery:
            self._oracle_checkpoint("Review Oracle validation errors", self._check_oracle_validation)
        elif payload.manual_lines:
            review_errors = self._oracle_validation_errors()
            manual_result = summary.setdefault(
                "manual_expenses", {"entered": [], "warnings": [], "oracle_amounts": {}},
            )
            for error in review_errors:
                warning = f"Oracle Review requires attention: {error}"
                if warning not in manual_result["warnings"]:
                    manual_result["warnings"].append(warning)
                self.set_status(f"REVIEW REQUIRED: {warning}")

        def finish_report() -> None:
            def confirm_submission() -> bool:
                number = self._confirmed_submission_number(payload.oracle_report_number)
                if not number:
                    return False
                summary.update(submitted=True, oracle_report_number=number)
                payload.oracle_report_number = number
                self.set_status(f"Oracle confirmed that expense report {number} was submitted.")
                return True

            if confirm_submission():
                return
            self.set_status("Saving the Oracle draft…")
            saved = self.click_save_button_wizard_in_any_frame(wizard_step=6, allow_unscoped=False)
            self._wait_for_oracle_page_stable()
            if confirm_submission():
                return
            if not saved:
                raise RuntimeError(
                    "Could not click Save on Oracle's final report step. "
                    "Check Review or Track Submitted Expense Reports in Oracle, then try again."
                )
            self._check_oracle_validation()
            summary["saved"] = True
            self.set_status("Oracle draft saved. Review it in Chromium and submit it there when ready.")

        self._oracle_checkpoint("Finish Oracle report", finish_report)

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    _MAX_RECOVERY_ATTEMPTS = 3
    _STEP_ADVANCE_TIMEOUT_MS = 45_000

    def submit(
        self,
        portal_url: str,
        payload: SubmissionPayload,
        *,
        resume_cdp_url: str | None = None,
        keep_browser_on_error: bool = True,
    ) -> dict[str, Any]:
        """Save the report as a draft in Oracle, leaving final submission to the user.

        When *resume_cdp_url* is provided, attempts to reconnect to an
        existing Chromium instance and resume from the detected wizard step.
        If reconnection fails or the wizard position cannot be determined,
        the browser is closed and the flow restarts from scratch.

        With a recovery callback, pause on failures and resume from the current
        wizard step after the user confirms. Without one, retain bounded
        automatic wizard recovery.

        Returns a summary dict with counts of actions taken.
        """
        if payload.manual_only and (payload.lines or not payload.manual_lines):
            raise RuntimeError("A cash/mileage-only draft needs manual expenses and no card charges.")
        succeeded = False
        cancelled = False
        draft_not_verified = False
        summary: dict[str, Any] = {
            "is_update": False,
            "transactions_selected": 0,
            "transactions_deselected": 0,
            "expense_types_set": 0,
            "receipts_attached": 0,
            "saved": False,
            "submitted": False,
        }
        purpose = payload.report_name or "travel"
        start_from_step = 0

        try:
            # --- Reconnect or launch fresh ---
            if resume_cdp_url:
                self.set_status("Reconnecting to existing browser…")
                if self._reconnect_to_cdp(resume_cdp_url):
                    detected = self._detect_wizard_step()
                    if detected:
                        start_from_step = detected
                        summary["resumed_from_step"] = detected
                        summary["is_update"] = bool(payload.oracle_report_number)
                        self.set_status(
                            f"Reconnected — resuming from Step {detected}."
                        )
                    else:
                        self.set_status(
                            "Cannot determine wizard position — restarting."
                        )
                        self.close_browser()
                else:
                    self.set_status(
                        "Browser no longer available — starting fresh."
                    )

            if start_from_step == 0:
                self._open_oracle_browser(portal_url)

                self._oracle_checkpoint("Oracle sign-in", lambda: self.wait_for_oracle_login(portal_url))
                assert self.browser_page is not None
                self.browser_page.wait_for_timeout(500)

                def open_report() -> None:
                    nonlocal purpose
                    page = self.browser_page
                    if not page or page.is_closed():
                        raise RuntimeError("The Oracle browser page is no longer open.")
                    target = payload.oracle_report_number or repr(purpose)
                    if self._detect_wizard_step():
                        raise RuntimeError(f"Return to Oracle Expenses Home before retrying {target}.")
                    self.set_status("Expanding iExpenses in Navigator…")
                    self._oracle_expand_nic_iexpenses_menu()
                    self._wait_for_oracle_page_stable(settle_ms=600)

                    def record_opened(number: str) -> None:
                        summary["is_update"] = True
                        if number:
                            summary["oracle_report_number"] = payload.oracle_report_number = number
                        self.set_status(f"Reopened Oracle report {number or target} for editing.")

                    state, number = "absent", ""
                    rejected: set[str] = set()
                    if payload.find_existing_report or payload.require_existing_report or payload.oracle_report_number:
                        self.set_status(f"Checking for existing report {target}…")
                        for _ in range(10):
                            state, number = self._open_matching_report(
                                purpose, payload.oracle_report_number,
                                check_submitted=bool(payload.require_existing_report or payload.oracle_report_number),
                                excluded_editable=tuple(rejected),
                            )
                            if state not in ("opened", "verify"):
                                break
                            self._wait_for_oracle_page_stable(settle_ms=600)
                            step = self._detect_wizard_step()
                            if not step:
                                self._check_oracle_validation()
                                raise RuntimeError(f"Oracle did not open the report wizard for {target}.")
                            if state == "verify":
                                field = self._visible_purpose_field() if step == 1 else None
                                actual = field.input_value(timeout=1200) if field is not None else ""
                                if not actual.strip():
                                    state = "clipped"
                                    break
                                if not self._same_purpose(actual, purpose):
                                    self.set_status(f"Skipped Oracle report {number}: its full Purpose does not match.")
                                    rejected.add(number)
                                    if not self._return_to_expenses_home():
                                        state = "blocked"
                                        break
                                    continue
                            record_opened(number)
                            return
                        else:
                            state = "blocked"
                    if state in ("clipped", "blocked") or (
                        (payload.require_existing_report or payload.oracle_report_number or rejected)
                        and state != "submitted"
                    ):
                        if payload.choose_draft and self._return_to_expenses_home():
                            state, number = self._open_matching_report(
                                purpose, "", check_submitted=False, choose_draft=payload.choose_draft,
                            )
                            if state == "opened":
                                self._wait_for_oracle_page_stable(settle_ms=600)
                                if self._detect_wizard_step():
                                    record_opened(number)
                                    return
                        guidance = (
                            "Confirm the number and status on Oracle Expenses Home."
                            if payload.oracle_report_number else
                            "Enter the exact Oracle report number on Submit, or explicitly start a new draft there."
                        )
                        raise OracleDraftNotVerified(
                            f"Oracle could not reopen {target} for editing. {guidance}\n"
                            "No report was changed. Check Update Expense Reports on Oracle Expenses Home."
                        )
                    if state == "submitted":
                        if payload.manual_lines:
                            raise OracleDraftNotVerified(
                                f"Oracle shows {target} was already submitted. "
                                "Check its cash and mileage entries before preparing a separate draft."
                            )
                        self.set_status(f"Report {target} was already submitted. Preparing a new draft with available charges.")
                        purpose = payload.report_name = payload.new_report_name or purpose
                        payload.oracle_report_number = ""
                        payload.require_existing_report = False
                    if not self.click_text_in_any_frame("Create Expense Report"):
                        raise RuntimeError("Could not open 'Create Expense Report'.")

                self._oracle_checkpoint("Open expense report", open_report)
                start_from_step = self._detect_wizard_step() or 1

            attempt = 0
            while True:
                try:
                    self._execute_wizard_steps(
                        start_from_step, payload.report_name or purpose, payload, summary,
                    )
                    break
                except OracleOperationCancelled:
                    raise
                except Exception as exc:
                    if self._request_recovery("Report wizard", exc):
                        def resume_step() -> int:
                            detected = self._detect_wizard_step()
                            if not detected:
                                raise RuntimeError("Return to the open report wizard in Chromium, then retry.")
                            if isinstance(exc, ManualCleanupError) and detected <= 4:
                                raise RuntimeError(
                                    "Review and correct the optional expense rows in Oracle, "
                                    "then advance past Step 4 before retrying."
                                )
                            return detected

                        start_from_step = self._oracle_checkpoint("Locate report wizard", resume_step)
                        self.set_status(f"Resuming report wizard from Step {start_from_step}.")
                        continue
                    if isinstance(exc, ManualCleanupError):
                        raise
                    if attempt >= self._MAX_RECOVERY_ATTEMPTS:
                        raise
                    if not self.browser_page:
                        raise
                    detected = self._detect_wizard_step()
                    if not detected:
                        raise
                    attempt += 1
                    start_from_step = detected
                    self.set_status(
                        f"Step failed: {exc} — detected Step {detected}, "
                        f"recovering (attempt "
                        f"{attempt + 1}/{self._MAX_RECOVERY_ATTEMPTS + 1})…"
                    )
                    self.browser_page.wait_for_timeout(2000)

            succeeded = True
            return summary
        except OracleOperationCancelled:
            cancelled = True
            raise
        except OracleDraftNotVerified:
            draft_not_verified = True
            raise
        finally:
            if cancelled:
                self.set_status("Report automation cancelled. No report was submitted by the app.")
            elif succeeded:
                self.set_status(
                    "Automation complete — Chromium remains open for review."
                )
            elif keep_browser_on_error and not draft_not_verified:
                self.set_status(
                    "Submission did not complete — click Submit again to "
                    "resume, or close the browser to start over."
                )
            if succeeded or keep_browser_on_error:
                self._detach_playwright()
            else:
                self.close_browser()
