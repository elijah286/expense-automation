"""
Local cache for scraped expense portal lines and LLM receipt-to-line matches.
Separate from llm_query_pending.json so unknown query kinds never block VPN replay.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from expense_match_normalize import normalize_date_for_match, normalize_merchant
from persistence.atomic_json import atomic_write_json, load_json_or_quarantine
from persistence.report_history import ReportHistoryStore

SCHEMA_VERSION = 1
MIN_ACCEPTED_MATCH_CONFIDENCE = 0.40
_PHOTOS_EXPORT_UUID_RE = re.compile(
    r"uuid=([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})"
)

EXPENSE_LINES_FILENAME = "expense_lines_cache.json"
RECEIPT_MATCH_FILENAME = "receipt_line_match.json"
APPROVED_MATCH_FILENAME = "receipt_match_approved.json"
MANUAL_MATCH_PREFIX = "manual:"
ANALYSES_SNAPSHOT_FILENAME = "receipt_analyses_snapshot.json"
EXPENSE_REPORT_GROUPS_FILENAME = "expense_report_groups.json"
SUBMITTED_RECEIPTS_FILENAME = "submitted_receipts.json"
KEPT_HISTORY_DOCUMENTS = "kept_history_documents"


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def expense_lines_cache_path(app_dir: Path) -> Path:
    return app_dir / EXPENSE_LINES_FILENAME


def receipt_line_match_path(app_dir: Path) -> Path:
    return app_dir / RECEIPT_MATCH_FILENAME


def approved_match_path(app_dir: Path) -> Path:
    return app_dir / APPROVED_MATCH_FILENAME


def receipt_analyses_snapshot_path(app_dir: Path) -> Path:
    return app_dir / ANALYSES_SNAPSHOT_FILENAME


def prune_receipt_sidecars_after_step2_scrape(
    app_dir: Path,
    new_lines: list[dict[str, Any]],
) -> list[Path]:
    """Drop removed Oracle line IDs; manual draft IDs and receipt scans have their own lifetimes.
    """
    valid_ids = {
        str(line.get("line_id", "") or "").strip()
        for line in new_lines
        if isinstance(line, dict) and str(line.get("line_id", "") or "").strip()
    }
    touched: list[Path] = []

    matches = load_receipt_line_matches(app_dir)
    stale_m = {lid for lid in matches.keys() - valid_ids if not lid.startswith(MANUAL_MATCH_PREFIX)}
    if stale_m:
        for lid in stale_m:
            matches.pop(lid, None)
        touched.append(save_receipt_line_matches(app_dir, matches))

    approved = load_approved_matches(app_dir)
    stale_a = {lid for lid in approved.keys() - valid_ids if not lid.startswith(MANUAL_MATCH_PREFIX)}
    if stale_a:
        for lid in stale_a:
            approved.pop(lid, None)
        touched.append(save_approved_matches(app_dir, approved))

    return touched


def save_expense_lines_cache(
    app_dir: Path,
    lines: list[dict[str, Any]],
    *,
    source: str = "step2_credit_card",
    oracle_scope: str | None = None,
) -> Path:
    path = expense_lines_cache_path(app_dir)
    app_dir.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {
        "version": SCHEMA_VERSION,
        "updated_at": _iso_now(),
        "source": source,
        "lines": lines,
    }
    if oracle_scope is not None:
        doc["oracle_scope"] = oracle_scope
    atomic_write_json(path, doc, indent=2, ensure_ascii=False)
    return path


def load_expense_lines_cache(app_dir: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    path = expense_lines_cache_path(app_dir)
    if not path.exists():
        return [], {}
    raw = load_json_or_quarantine(path, {})
    if not isinstance(raw, dict):
        return [], {}
    lines = raw.get("lines")
    if not isinstance(lines, list):
        return [], raw
    return [x for x in lines if isinstance(x, dict)], raw


def credit_transaction_key(row: dict[str, Any]) -> tuple[str, ...]:
    """Use Oracle's receipt fields without relying on row position or a local ID."""
    return tuple(str(row.get(field) or "").strip() for field in (
        "merchant_name", "transaction_date", "currency", "amount",
    ))


def _scrape_key(row: dict[str, Any]) -> tuple[str, ...]:
    """Ignore presentation changes, keeping refunds and currencies distinct."""
    merchant, date, currency, amount = credit_transaction_key(row)
    amount = " ".join(amount.upper().split()).replace("−", "-")
    currency = currency.upper()
    suffix = re.fullmatch(r"(.+?)\s+([A-Z]{3})", amount)
    if suffix and currency in ("", suffix[2]):
        amount, currency = suffix.groups()
    if amount.startswith("(") and amount.endswith(")"):
        amount = "-" + amount[1:-1]
    if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", amount):
        amount = amount.replace(",", "")
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", amount):
        amount = format(Decimal(amount), "f")
        if "." in amount:
            amount = amount.rstrip("0").rstrip(".")
    return normalize_merchant(merchant), normalize_date_for_match(date), currency, amount


def reconcile_scraped_transactions(
    app_dir: Path, rows: list[dict[str, Any]], *, oracle_scope: str, confirm_legacy_scope: bool,
) -> dict[str, int]:
    """Merge a verified refresh without pruning local work or guessing which duplicate disappeared."""
    before, meta = load_expense_lines_cache(app_dir)
    previous_scope = meta.get("oracle_scope")
    if before and previous_scope is None and not confirm_legacy_scope:
        raise RuntimeError(
            "Confirm that the previous transactions came from this Oracle account before updating the list."
        )
    if before and previous_scope is not None and previous_scope != oracle_scope:
        raise RuntimeError(
            "The existing transactions came from a different Oracle account or responsibility. "
            "Use the original account and responsibility to refresh them. No transactions were removed."
        )

    # Keep a queue per charge, including transactions absent on the last refresh.
    # A duplicate is an additional occurrence, never a reason to invalidate both IDs.
    existing = defaultdict(list)
    for line in before:
        existing[_scrape_key(line)].append(line)
    counts = Counter(map(_scrape_key, rows))
    shrinking = {key for key, group in existing.items() if 0 < counts[key] < len(group)}
    consumed = Counter()
    merged = []
    added = 0
    for row in rows:
        key = _scrape_key(row)
        if key in shrinking:
            # We cannot know which copy disappeared. Retain the entire original
            # group below, without pairing any approval with a fresh row position.
            continue
        ordinal = consumed[key]
        consumed[key] += 1
        group = existing[key]
        if ordinal < len(group):
            line = dict(group[ordinal])
        else:
            line = {"line_id": uuid4().hex}
            added += 1
        # Only the portal owns these fields. Never import an ID or overwrite a
        # classification, receipt decision or description from scraped data.
        for field in ("merchant_name", "transaction_date", "currency", "amount", "billed_currency", "billed_amount",
                      "page_index", "row_index", "merchant_location"):
            if field in row:
                line[field] = row[field]
            else:
                line.pop(field, None)
        line.pop("scrape_issue", None)
        merged.append(line)

    uncertain = missing = 0
    for key, group in existing.items():
        for old in group[consumed[key]:]:
            line = dict(old)
            line.pop("page_index", None)
            line.pop("row_index", None)
            if key in shrinking:
                line["scrape_issue"] = "fewer_copies"
                uncertain += 1
            else:
                line["scrape_issue"] = "not_seen"
                missing += 1
            merged.append(line)

    # A single atomic write. Matches, approvals and report memberships still
    # reference the original IDs and don't need to be rewritten or pruned.
    save_expense_lines_cache(app_dir, merged, oracle_scope=oracle_scope)
    return {
        "scraped": len(rows), "before": len(before), "after": len(merged),
        "preserved": len(before), "new": added, "removed": 0,
        "ambiguous": uncertain, "not_seen": missing,
    }


def remove_expense_lines_by_ids(app_dir: Path, line_ids: set[str]) -> tuple[int, int]:
    """
    Remove scraped lines with those line_ids from expense_lines_cache.json.
    Drops matching keys from receipt_line_match.json and receipt_match_approved.json.
    Does not modify receipt analyses, snapshots, or the Documents file list.
    Returns (removed_count, remaining_line_count).
    """
    ids = {str(x).strip() for x in line_ids if str(x).strip()}
    if not ids:
        lines, _ = load_expense_lines_cache(app_dir)
        return 0, len(lines)

    lines, meta = load_expense_lines_cache(app_dir)
    if not lines:
        return 0, 0

    kept: list[dict[str, Any]] = []
    removed = 0
    for row in lines:
        lid = str(row.get("line_id", "") or "").strip()
        if lid and lid in ids:
            removed += 1
            continue
        kept.append(row)

    if removed == 0:
        return 0, len(lines)

    source = str(meta.get("source", "") or "step2_credit_card")
    save_expense_lines_cache(app_dir, kept, source=source, oracle_scope=meta.get("oracle_scope"))

    matches = load_receipt_line_matches(app_dir)
    for lid in ids:
        matches.pop(lid, None)
    save_receipt_line_matches(app_dir, matches)

    approved = load_approved_matches(app_dir)
    for lid in ids:
        approved.pop(lid, None)
    save_approved_matches(app_dir, approved)

    return removed, len(kept)


def save_receipt_line_matches(
    app_dir: Path,
    matches: dict[str, dict[str, Any]],
) -> Path:
    path = receipt_line_match_path(app_dir)
    app_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "version": SCHEMA_VERSION,
        "updated_at": _iso_now(),
        "matches": matches,
    }
    atomic_write_json(path, doc, indent=2, ensure_ascii=False)
    return path


def approval_matches_receipt(match: dict, approval: dict) -> bool:
    """An approval belongs to a particular file and payment, never just a line ID."""
    source = approval.get("source_file")
    return bool(source and approval.get("approved", True) is True
                and source == match.get("best_receipt")
                and (approval.get("receipt_payment") or "") == (match.get("receipt_payment") or ""))


def load_receipt_line_matches(
    app_dir: Path, *, inactive_receipt: Callable[[str], bool] | None = None,
) -> dict[str, dict[str, Any]]:
    path = receipt_line_match_path(app_dir)
    if not path.exists():
        return {}
    raw = load_json_or_quarantine(path, {})
    if not isinstance(raw, dict):
        return {}
    m = raw.get("matches")
    if not isinstance(m, dict):
        return {}
    out: dict[str, dict[str, Any]] = {
        str(k): dict(v) if isinstance(v, dict) else {} for k, v in m.items()
    }
    if inactive_receipt is None:
        inactive_receipt = inactive_receipt_filter(app_dir)
    analyses = load_analyses_snapshot(app_dir)
    valid_files = {
        source for a in analyses if (source := str(a.get("source_file") or "").strip())
        and not inactive_receipt(source)
    }
    if not valid_files:
        return out
    from receipt_matching import normalize_best_receipt_path

    changed = False
    approvals = None
    for lid, blk in out.items():
        if not isinstance(blk, dict):
            continue
        cur_best = str(blk.get("best_receipt") or "").strip()
        # Don't repair an archived reference to a different file with the same name.
        if inactive_receipt(cur_best):
            continue
        conf_raw = blk.get("confidence")
        try:
            conf_f = float(conf_raw) if conf_raw is not None and str(conf_raw).strip() != "" else 0.0
        except (TypeError, ValueError):
            conf_f = 0.0
        # Scores limit automatic links. A deliberate choice can have a low
        # suggestion score. Preserve it only with its exact saved approval.
        if cur_best and conf_f < MIN_ACCEPTED_MATCH_CONFIDENCE:
            if blk.get("user_selected") is True and approvals is None:
                approvals = load_approved_matches(app_dir)
            if not (blk.get("user_selected") is True and approval_matches_receipt(blk, (approvals or {}).get(lid, {}))):
                blk["best_receipt"] = None
                changed = True
        if not str(blk.get("reason") or "").strip() and not str(blk.get("best_receipt") or "").strip():
            blk["reason"] = "Receipt missing."
            changed = True
        raw_br = blk.get("best_receipt")
        cur = str(raw_br or "").strip()
        fixed = normalize_best_receipt_path(raw_br, valid_files)
        if fixed and fixed != cur:
            blk["best_receipt"] = fixed
            changed = True
    if changed:
        save_receipt_line_matches(app_dir, out)
    return out


def validate_lines_cache_for_match(app_dir: Path) -> tuple[bool, str]:
    lines, _ = load_expense_lines_cache(app_dir)
    if not lines:
        return False, f"No scraped lines in {expense_lines_cache_path(app_dir)}. Run VPN flow through Step 2 first."
    return True, ""


def validate_matches_for_attach(app_dir: Path) -> tuple[bool, str]:
    ok, err = validate_lines_cache_for_match(app_dir)
    if not ok:
        return False, err
    m = load_receipt_line_matches(app_dir)
    if not m:
        return (
            False,
            f"No receipt matches in {receipt_line_match_path(app_dir)}. "
            "Run receipt matching (VPN off) first.",
        )
    return True, ""


def save_approved_matches(app_dir: Path, approved: dict[str, dict[str, Any]]) -> Path:
    path = approved_match_path(app_dir)
    app_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "version": SCHEMA_VERSION,
        "updated_at": _iso_now(),
        "approved": approved,
    }
    atomic_write_json(path, doc, indent=2, ensure_ascii=False)
    return path


def load_approved_matches(app_dir: Path) -> dict[str, dict[str, Any]]:
    path = approved_match_path(app_dir)
    if not path.exists():
        return {}
    raw = load_json_or_quarantine(path, {})
    if not isinstance(raw, dict):
        return {}
    a = raw.get("approved")
    if not isinstance(a, dict):
        return {}
    return {str(k): dict(v) if isinstance(v, dict) else {} for k, v in a.items()}


def validate_approved_for_attach(app_dir: Path) -> tuple[bool, str]:
    ok, err = validate_lines_cache_for_match(app_dir)
    if not ok:
        return False, err
    a = load_approved_matches(app_dir)
    if not a:
        return (
            False,
            f"No approved matches in {approved_match_path(app_dir)}. "
            "Use Create report on the Expense report tab (after lines have receipt files).",
        )
    analyses = load_analyses_snapshot(app_dir)
    existing_analysis_paths: list[Path] = []
    analysis_by_basename: dict[str, list[Path]] = {}
    for analysis in analyses:
        p = Path(str((analysis or {}).get("source_file", "") or "").strip()).expanduser()
        if not p.is_file():
            continue
        existing_analysis_paths.append(p)
        k = p.name.lower()
        arr = analysis_by_basename.setdefault(k, [])
        ps = str(p)
        if all(str(x) != ps for x in arr):
            arr.append(p)

    def _uuid_token(path_str: str) -> str:
        m = _PHOTOS_EXPORT_UUID_RE.search(path_str or "")
        return m.group(1).lower() if m else ""

    def _attachable(path_str: str) -> bool:
        p = Path(path_str).expanduser()
        if p.is_file():
            return True
        if not p.name:
            return False
        hits = analysis_by_basename.get(p.name.lower(), [])
        if len(hits) == 1:
            return True
        u = _uuid_token(path_str)
        if u and hits:
            return any(u in str(h).lower() for h in hits)
        if u and existing_analysis_paths:
            return any(u in str(h).lower() for h in existing_analysis_paths)
        return False

    with_file = 0
    for _lid, block in a.items():
        sf = str((block or {}).get("source_file", "") or "").strip()
        if sf and _attachable(sf):
            with_file += 1
    if with_file == 0:
        return (
            False,
            "Approved rows exist but no attachable file paths were found. "
            "Fix paths in the review dialog or re-import receipts from a stable folder.",
        )
    return True, ""


def save_analyses_snapshot(app_dir: Path, analyses: list[dict[str, Any]]) -> Path:
    path = receipt_analyses_snapshot_path(app_dir)
    app_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "version": SCHEMA_VERSION,
        "updated_at": _iso_now(),
        "analyses": analyses,
    }
    atomic_write_json(path, doc, indent=2, ensure_ascii=False)
    return path


def load_analyses_snapshot(app_dir: Path) -> list[dict[str, Any]]:
    path = receipt_analyses_snapshot_path(app_dir)
    if not path.exists():
        return []
    raw = load_json_or_quarantine(path, {})
    if not isinstance(raw, dict):
        return []
    a = raw.get("analyses")
    if not isinstance(a, list):
        return []
    return [x for x in a if isinstance(x, dict)]


def _normalize_vendor_key_local(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


def load_vendor_expense_types_flat(app_dir: Path) -> dict[str, str]:
    """Same keys as the Expense report vendor cache file (normalized merchant -> expense type)."""
    path = app_dir / "vendor_expense_types.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    inner = raw.get("vendors") if isinstance(raw.get("vendors"), dict) else raw
    out: dict[str, str] = {}
    for k, v in inner.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        key = _normalize_vendor_key_local(k)
        val = v.strip()
        if key and val:
            out[key] = val
    return out


def expense_report_groups_path(app_dir: Path) -> Path:
    return app_dir / EXPENSE_REPORT_GROUPS_FILENAME


def load_expense_report_groups(app_dir: Path) -> dict[str, dict[str, Any]]:
    path = expense_report_groups_path(app_dir)
    if not path.exists():
        return {}
    raw = load_json_or_quarantine(path, {})
    if not isinstance(raw, dict):
        return {}
    reports = raw.get("reports")
    if not isinstance(reports, dict):
        return {}
    return {
        str(k): dict(v) if isinstance(v, dict) else {}
        for k, v in reports.items()
    }


def save_expense_report_groups(
    app_dir: Path,
    reports: dict[str, dict[str, Any]],
) -> Path:
    path = expense_report_groups_path(app_dir)
    app_dir.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {
        "version": SCHEMA_VERSION,
        "updated_at": _iso_now(),
        "reports": reports,
    }
    atomic_write_json(path, doc, indent=2, ensure_ascii=False)
    return path


def persist_expense_line_derived_fields(
    app_dir: Path,
    matches: dict[str, dict[str, Any]] | None = None,
    vendor_by_key: dict[str, str] | None = None,
) -> Path | None:
    """Copy receipt-match + expense-type results onto each scraped line in expense_lines_cache.json.

    Sidecar files (receipt_line_match.json, vendor_expense_types.json) remain authoritative for
    automation, but embedded *cached_* keys let the Expense report grid repopulate after relaunch
    even when in-memory state was not saved, and give a single cache file to inspect/back up.
    """
    lines, meta = load_expense_lines_cache(app_dir)
    if not lines:
        return None
    if matches is None:
        matches = load_receipt_line_matches(app_dir)
    if vendor_by_key is None:
        vendor_by_key = load_vendor_expense_types_flat(app_dir)
    at = _iso_now()
    for row in lines:
        if not isinstance(row, dict):
            continue
        lid = str(row.get("line_id", "") or "").strip()
        if not lid:
            continue
        blk = matches.get(lid) or {}
        if not isinstance(blk, dict):
            blk = {}
        vk = _normalize_vendor_key_local(str(row.get("merchant_name", "") or ""))
        et = (vendor_by_key.get(vk, "") or "").strip() if vk else ""
        row["cached_analysis_at"] = at
        row["cached_expense_type"] = et
        row["cached_best_receipt"] = str(blk.get("best_receipt") or "").strip()
        conf = blk.get("confidence", "")
        row["cached_match_confidence"] = conf if conf is not None else ""
        row["cached_match_reason"] = str(blk.get("reason") or "").strip()[:500]
    source = str(meta.get("source") or "step2_credit_card")
    return save_expense_lines_cache(app_dir, lines, source=source, oracle_scope=meta.get("oracle_scope"))


# ---------------------------------------------------------------------------
# Submitted receipts — tracks files actually attached to an Oracle report
# ---------------------------------------------------------------------------

def submitted_receipts_path(app_dir: Path) -> Path:
    return app_dir / SUBMITTED_RECEIPTS_FILENAME


def load_submitted_receipts(app_dir: Path) -> dict[str, dict[str, Any]]:
    """Return {source_file: {line_id, submitted_at, ...}} for receipts attached to Oracle."""
    path = submitted_receipts_path(app_dir)
    if not path.exists():
        return {}
    raw = load_json_or_quarantine(path, {})
    if not isinstance(raw, dict):
        return {}
    entries = raw.get("submitted")
    if not isinstance(entries, dict):
        return {}
    return {str(k): dict(v) if isinstance(v, dict) else {} for k, v in entries.items()}


def save_submitted_receipts(app_dir: Path, submitted: dict[str, dict[str, Any]]) -> Path:
    path = submitted_receipts_path(app_dir)
    app_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "version": SCHEMA_VERSION,
        "updated_at": _iso_now(),
        "submitted": submitted,
    }
    atomic_write_json(path, doc, indent=2, ensure_ascii=False)
    return path


def record_submitted_receipt(
    app_dir: Path,
    *,
    source_file: str,
    line_id: str,
) -> None:
    """Mark a single receipt as attached to an Oracle expense report."""
    submitted = load_submitted_receipts(app_dir)
    submitted[source_file] = {
        "line_id": line_id,
        "submitted_at": _iso_now(),
    }
    save_submitted_receipts(app_dir, submitted)


# ---------------------------------------------------------------------------
# Report deletion — removes transactions + documents, keeps vendor types
# ---------------------------------------------------------------------------

def delete_report_with_data(
    app_dir: Path,
    report_id: str,
) -> dict[str, Any]:
    """Delete a report group and all associated transactions, matches, and receipt documents.

    Preserves vendor_expense_types.json so merchant classifications survive for future reports.
    Returns a summary dict with counts of removed items.
    """
    reports = load_expense_report_groups(app_dir)
    report = reports.get(report_id)
    if not report:
        return {"error": "Report not found", "report_id": report_id}

    line_ids = report.get("line_ids", [])
    line_id_set = {str(lid).strip() for lid in line_ids if str(lid).strip()}
    report_name = str(report.get("name", "")).strip() or "Untitled"

    receipt_files_to_remove: set[str] = set()

    if line_id_set:
        approved = load_approved_matches(app_dir)
        matches = load_receipt_line_matches(app_dir)
        for lid in line_id_set:
            sf = str((approved.get(lid) or {}).get("source_file", "") or "").strip()
            if sf:
                receipt_files_to_remove.add(sf)
            sf2 = str((matches.get(lid) or {}).get("best_receipt", "") or "").strip()
            if sf2:
                receipt_files_to_remove.add(sf2)

    removed_lines, remaining_lines = (0, 0)
    if line_id_set:
        removed_lines, remaining_lines = remove_expense_lines_by_ids(app_dir, line_id_set)

    removed_analyses = 0
    if receipt_files_to_remove:
        analyses = load_analyses_snapshot(app_dir)
        kept_analyses = []
        for a in analyses:
            sf = str(a.get("source_file", "")).strip()
            if sf in receipt_files_to_remove:
                removed_analyses += 1
            else:
                kept_analyses.append(a)
        if removed_analyses:
            save_analyses_snapshot(app_dir, kept_analyses)

        state_path = app_dir / "state.json"
        if state_path.exists():
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except Exception:
                state = {}
            rp = state.get("receipt_paths", [])
            if isinstance(rp, list):
                state["receipt_paths"] = [p for p in rp if p not in receipt_files_to_remove]
                state_path.write_text(
                    json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8"
                )

        submitted = load_submitted_receipts(app_dir)
        sub_changed = False
        for sf in receipt_files_to_remove:
            if sf in submitted:
                submitted.pop(sf)
                sub_changed = True
        if sub_changed:
            save_submitted_receipts(app_dir, submitted)

    deleted_files = 0
    for sf in receipt_files_to_remove:
        p = Path(sf).expanduser()
        if p.is_file():
            try:
                p.unlink()
                deleted_files += 1
            except OSError:
                pass

    reports.pop(report_id, None)
    save_expense_report_groups(app_dir, reports)

    return {
        "report_name": report_name,
        "removed_lines": removed_lines,
        "remaining_lines": remaining_lines,
        "removed_analyses": removed_analyses,
        "deleted_files": deleted_files,
        "receipt_files_removed": len(receipt_files_to_remove),
    }


def get_report_submission_status(
    app_dir: Path,
    report_id: str,
) -> str:
    """Return 'Submitted', 'Partial', or 'Not submitted' for a given report."""
    reports = load_expense_report_groups(app_dir)
    report = reports.get(report_id)
    if not report:
        return "Unknown"
    line_ids = report.get("line_ids", [])
    if not line_ids:
        return "Empty"

    line_id_set = {str(lid).strip() for lid in line_ids if str(lid).strip()}
    if not line_id_set:
        return "Empty"

    submitted = load_submitted_receipts(app_dir)
    submitted_line_ids: set[str] = set()
    for _sf, block in submitted.items():
        lid = str((block or {}).get("line_id", "") or "").strip()
        if lid:
            submitted_line_ids.add(lid)

    overlap = line_id_set & submitted_line_ids
    if not overlap:
        return "Not submitted"
    if overlap == line_id_set:
        return "Submitted"
    return "Partial"


# ---------------------------------------------------------------------------
# Soft-delete / pending-deletion support
# ---------------------------------------------------------------------------

PENDING_DELETION_FILENAME = "pending_deletion.json"


def _pending_deletion_path(app_dir: Path) -> Path:
    return app_dir / PENDING_DELETION_FILENAME


def load_pending_deletions(app_dir: Path) -> dict[str, Any]:
    return load_json_or_quarantine(_pending_deletion_path(app_dir), {})


def save_pending_deletions(app_dir: Path, data: dict[str, Any]) -> None:
    atomic_write_json(_pending_deletion_path(app_dir), data)


def load_receipt_state(app_dir: Path) -> dict[str, Any]:
    try:
        state = json.loads((app_dir / "state.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError("Invalid saved document state.")
    return state


def receipt_path_key(path: str) -> str:
    from receipt_matching import decode_receipt_path

    return os.path.normcase(os.path.realpath(os.path.expanduser(decode_receipt_path(path))))


def _history_receipt_keys(
    app_dir: Path, reports: list[dict[str, Any]], path_key: Callable[[str], str],
) -> tuple[set[str], set[str]]:
    pending = load_pending_deletions(app_dir)
    active_reports = load_expense_report_groups(app_dir) if reports else {}
    known_archives = {report["id"] for report in reports}
    kept = {
        entry["history_id"] for entry in pending.values()
        if entry.get("keep_documents") and entry.get("history_id") in known_archives
    }
    if any("keep_documents" not in report for report in reports):
        saved = load_receipt_state(app_dir).get(KEPT_HISTORY_DOCUMENTS, [])
        if not isinstance(saved, list) or not all(isinstance(item, str) for item in saved):
            raise ValueError("Invalid saved 'Keep receipt documents' choices.")
        kept.update(saved)

    hidden = {
        path_key(path) for entry in pending.values()
        if not entry.get("keep_documents") and entry.get("history_id") not in known_archives
        for path in entry.get("receipt_files", []) if isinstance(path, str) and path.strip()
    }
    seen: set[str] = set()
    reusable: set[str] = set()
    for report in reports:  # The latest archive determines whether a reused original stays active.
        sources = {
            path_key(path) for receipt in report["receipts"]
            if isinstance(path := receipt.get("source_file"), str) and path.strip()
        }
        if report.get("report_id") not in active_reports and report["id"] not in kept and not report.get("keep_documents"):
            hidden.update(sources - seen)
        else:
            reusable.update(sources - seen)
        seen.update(sources)
    return hidden, reusable


def reusable_history_receipt_keys(app_dir: Path) -> set[str]:
    """Identify originals intentionally kept or returned by restoring a report."""
    hidden, reusable = _history_receipt_keys(app_dir, ReportHistoryStore(app_dir).list(), cache(receipt_path_key))
    return reusable - hidden


def inactive_receipt_filter(
    app_dir: Path, history: list[dict[str, Any]] | None = None,
) -> Callable[[str], bool]:
    """Keep archived originals inactive after the restore countdown has ended."""
    path_key = cache(receipt_path_key)
    store = ReportHistoryStore(app_dir)
    reports = store.list() if history is None else history
    hidden, _ = _history_receipt_keys(app_dir, reports, path_key)
    history_root = Path(path_key(str(store.root)))

    def inactive(path: str) -> bool:
        if not path.strip():
            return False
        key = path_key(path)
        return key in hidden or Path(key).is_relative_to(history_root)

    return inactive


def soft_delete_report(
    app_dir: Path,
    report_id: str,
    countdown_days: int = 5,
    *,
    keep_documents: bool = False,
    inactive_receipt: Callable[[str], bool] | None = None,
    history_id: str | None = None,
    excluded_line_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Mark a report and its data for deferred deletion.

    Hides the report from normal views immediately but preserves all
    data on disk.  After *countdown_days* the caller can purge via
    ``purge_expired_deletions``.

    When *keep_documents* is True, the report's receipt files (and their
    analyses) are preserved at purge time — only the transactions are
    removed.  Use this when receipts may be shared with other expenses.
    """
    reports = load_expense_report_groups(app_dir)
    report = reports.get(report_id)
    if not report:
        return {"error": "Report not found", "report_id": report_id}

    line_ids = report.get("line_ids", [])
    line_id_set = {str(lid).strip() for lid in line_ids if str(lid).strip()}
    if excluded_line_ids:
        line_id_set.difference_update(excluded_line_ids)
    report_name = str(report.get("name", "")).strip() or "Untitled"

    receipt_files: list[str] = []
    if line_id_set:
        approved = load_approved_matches(app_dir)
        matches = load_receipt_line_matches(app_dir, inactive_receipt=inactive_receipt)
        seen: set[str] = set()
        for lid in line_id_set:
            sf = str((approved.get(lid) or {}).get("source_file", "") or "").strip()
            if sf and sf not in seen:
                receipt_files.append(sf)
                seen.add(sf)
            sf2 = str((matches.get(lid) or {}).get("best_receipt", "") or "").strip()
            if sf2 and sf2 not in seen:
                receipt_files.append(sf2)
                seen.add(sf2)
        if inactive_receipt is not None:
            receipt_files = [source for source in receipt_files if not inactive_receipt(source)]

    now = _iso_now()
    delete_after = (
        datetime.now(timezone.utc) + timedelta(days=countdown_days)
    ).isoformat()

    pending = load_pending_deletions(app_dir)
    pending[report_id] = {
        "report_id": report_id,
        "report_name": report_name,
        "line_ids": sorted(line_id_set),
        "receipt_files": receipt_files,
        "keep_documents": bool(keep_documents),
        "marked_at": now,
        "delete_after": delete_after,
        "countdown_days": countdown_days,
    }
    if history_id is not None:
        pending[report_id]["history_id"] = history_id
    save_pending_deletions(app_dir, pending)

    reports.pop(report_id, None)
    save_expense_report_groups(app_dir, reports)

    if line_id_set:
        lines, meta = load_expense_lines_cache(app_dir)

        hidden_lines = [l for l in lines if str(l.get("line_id", "")).strip() in line_id_set]
        kept = [l for l in lines if str(l.get("line_id", "")).strip() not in line_id_set]
        save_expense_lines_cache(app_dir, kept, oracle_scope=meta.get("oracle_scope"))

        pending[report_id]["cached_lines"] = hidden_lines

        cached_matches, cached_approved = _snapshot_matches_for_soft_delete(app_dir, line_id_set)
        pending[report_id]["cached_matches"] = cached_matches
        pending[report_id]["cached_approved"] = cached_approved
        save_pending_deletions(app_dir, pending)

        _remove_lines_from_matches(app_dir, line_id_set)

    return {
        "report_name": report_name,
        "line_count": len(line_id_set),
        "receipt_count": len(receipt_files),
        "documents_kept": bool(keep_documents),
        "delete_after": delete_after,
    }


def _snapshot_matches_for_soft_delete(
    app_dir: Path, line_id_set: set[str]
) -> tuple[dict, dict]:
    """Capture match/approval data before removing, so we can restore later."""
    matches = load_receipt_line_matches(app_dir)
    approved = load_approved_matches(app_dir)
    cached_matches = {lid: matches[lid] for lid in line_id_set if lid in matches}
    cached_approved = {lid: approved[lid] for lid in line_id_set if lid in approved}
    return cached_matches, cached_approved


def _remove_lines_from_matches(app_dir: Path, line_id_set: set[str]) -> None:
    """Remove match and approval entries for line_ids."""
    matches = load_receipt_line_matches(app_dir)
    changed = False
    for lid in line_id_set:
        if lid in matches:
            matches.pop(lid)
            changed = True
    if changed:
        save_receipt_line_matches(app_dir, matches)

    approved = load_approved_matches(app_dir)
    changed_a = False
    for lid in line_id_set:
        if lid in approved:
            approved.pop(lid)
            changed_a = True
    if changed_a:
        save_approved_matches(app_dir, approved)


def restore_pending_deletion(app_dir: Path, report_id: str) -> dict[str, Any]:
    """Restore a soft-deleted report back into active views."""
    pending = load_pending_deletions(app_dir)
    entry = pending.get(report_id)
    if not entry:
        return {"error": "Pending deletion not found", "report_id": report_id}

    report_name = entry.get("report_name", "Untitled")
    line_ids = entry.get("line_ids", [])
    receipt_files = entry.get("receipt_files", [])
    cached_lines = entry.get("cached_lines", [])
    cached_matches = entry.get("cached_matches", {})
    cached_approved = entry.get("cached_approved", {})

    reports = load_expense_report_groups(app_dir)
    reports[report_id] = {
        "id": report_id,
        "name": report_name,
        "created_at": entry.get("marked_at", _iso_now()),
        "line_ids": line_ids,
    }
    save_expense_report_groups(app_dir, reports)

    if cached_lines:
        lines, meta = load_expense_lines_cache(app_dir)
        existing_ids = {str(l.get("line_id", "")).strip() for l in lines}
        for cl in cached_lines:
            lid = str(cl.get("line_id", "")).strip()
            if lid and lid not in existing_ids:
                lines.append(cl)
        save_expense_lines_cache(app_dir, lines, oracle_scope=meta.get("oracle_scope"))

    if cached_matches:
        matches = load_receipt_line_matches(app_dir)
        matches.update(cached_matches)
        save_receipt_line_matches(app_dir, matches)

    if cached_approved:
        approved = load_approved_matches(app_dir)
        approved.update(cached_approved)
        save_approved_matches(app_dir, approved)

    pending.pop(report_id, None)
    save_pending_deletions(app_dir, pending)

    return {
        "report_name": report_name,
        "restored_lines": len(line_ids),
        "restored_receipts": len(receipt_files),
    }


def purge_expired_deletions(
    app_dir: Path, *, can_purge_receipt: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """Permanently delete reports whose countdown has expired."""
    pending = load_pending_deletions(app_dir)
    if not pending:
        return []

    now = datetime.now(timezone.utc)
    purged: list[dict[str, Any]] = []
    remaining: dict[str, Any] = {}

    for rid, entry in pending.items():
        delete_after_str = entry.get("delete_after", "")
        try:
            delete_after = datetime.fromisoformat(delete_after_str)
        except (ValueError, TypeError):
            remaining[rid] = entry
            continue

        if now >= delete_after:
            keep_documents = bool(entry.get("keep_documents"))
            receipt_files = entry.get("receipt_files", [])
            deleted_files = 0
            if not keep_documents:
                if can_purge_receipt is not None:
                    receipt_files = [source for source in receipt_files if can_purge_receipt(source)]
                for sf in receipt_files:
                    p = Path(sf).expanduser()
                    if p.is_file():
                        try:
                            p.unlink()
                            deleted_files += 1
                        except OSError:
                            pass

                analyses = load_analyses_snapshot(app_dir)
                receipt_set = set(receipt_files)
                kept_analyses = [a for a in analyses if str(a.get("source_file", "")).strip() not in receipt_set]
                if len(kept_analyses) != len(analyses):
                    save_analyses_snapshot(app_dir, kept_analyses)

            purged.append({
                "report_id": rid,
                "report_name": entry.get("report_name", ""),
                "deleted_files": deleted_files,
                "documents_kept": keep_documents,
            })
        else:
            remaining[rid] = entry

    save_pending_deletions(app_dir, remaining)
    return purged
