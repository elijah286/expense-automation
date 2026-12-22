"""
Data-access layer for the web UI.

Reads/writes the same JSON caches under ~/.expense-automator that the
Tk app and automation modules use, so both UIs stay in sync.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import threading
import uuid as _uuid
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any

from expense_lines_cache import (
    KEPT_HISTORY_DOCUMENTS,
    MANUAL_MATCH_PREFIX,
    approval_matches_receipt,
    credit_transaction_key,
    delete_report_with_data,
    get_report_submission_status,
    inactive_receipt_filter,
    load_analyses_snapshot,
    load_approved_matches,
    load_expense_lines_cache,
    load_expense_report_groups,
    load_pending_deletions,
    load_receipt_line_matches,
    load_receipt_state,
    load_submitted_receipts,
    load_vendor_expense_types_flat,
    purge_expired_deletions,
    receipt_path_key,
    reconcile_scraped_transactions,
    remove_expense_lines_by_ids,
    restore_pending_deletion,
    reusable_history_receipt_keys,
    save_approved_matches,
    save_expense_lines_cache,
    save_expense_report_groups,
    save_receipt_line_matches,
    save_analyses_snapshot,
    save_pending_deletions,
    soft_delete_report,
)
import keychain_credentials
from browser.reliability import (
    CardSelectionReview, OracleDraftChooser, OracleDraftNotVerified, OracleOperationCancelled, OracleRecovery,
)
from browser.runtime import BrowserWindow
from expense_match_normalize import parse_transaction_amount
from classification.service import vendor_expense_type
from matching.location import photo_taken_date
from matching.payments import (
    is_paired_payment, payment_is_reserved, payment_reference, receipt_reservations, separate_card_payments,
    verified_pair_keys,
)
from matching.pipeline import (
    DEFAULT_DATE_WINDOW_DAYS, approved_merchant_aliases, available_equal_payment, has_card_payment_evidence,
    mileage_evidence_agrees, receipt_match_evidence, should_recheck_split,
)
from matching.receipt_dates import contextual_date_fields, shows_cancellation
from matching.receipt_filename import filename_fields, missing_seller
from matching.receipt_details import MAX_DESCRIPTION_LENGTH, document_details, suggest_receipt_details, valid_rich_description
from matching.purchase_history import PurchaseHistory
from matching.recommendations import competing_payment, rank_suggestions, review_payment, verified_pair_proposals
from persistence.atomic_json import atomic_write_json
from persistence.report_history import ReportHistoryStore
from persistence.vendor_memory import VendorMemoryStore
from local_qwen import LocalResourceError, local_resource_message
from receipt_ai import (
    DEFAULT_OPENAI_MODEL, DEFAULT_RECEIPT_MODE, ReceiptAIConfig, ReceiptAIPreferences, ReceiptMode,
    english_translation, receipt_scan_conflicts,
)
from web.manual_expenses import ManualExpense, ManualExpenseStore
from web.usage_reporting import report_submission_start

APP_DIR = Path.home() / ".expense-automator"
ESTIMATED_MINUTES_PER_ASSISTED_LINE = 5
ESTIMATED_MINUTES_PER_ASSISTED_REPORT = 20
UNCATEGORIZED_REPORT_ID = "__uncategorized__"


class ReceiptAlreadyLinked(ValueError):
    """A manual choice would reuse a receipt with no verified separate payment."""


def _estimate_impact_minutes(lines: int, reports: int) -> int:
    return lines * ESTIMATED_MINUTES_PER_ASSISTED_LINE + reports * ESTIMATED_MINUTES_PER_ASSISTED_REPORT


def _clean_expense_type_options(options: object) -> list[str]:
    if not isinstance(options, list):
        return []
    cleaned: dict[str, str] = {}
    for option in options:
        if isinstance(option, str):
            label = " ".join(option.split())
            if label and not re.match(r"(?i)^(?:please\s+)?select\b|^-+$", label):
                cleaned.setdefault(label.casefold(), label)
    return list(cleaned.values())


def _line_expense_type(match: dict, options: list[str]) -> str:
    suggested = match.get("suggested_expense_type")
    eligible = match.get("best_receipt") or _receipt_missing_marked(match.get("reason"))
    return suggested if eligible and isinstance(suggested, str) and suggested in options else ""


def _expense_type_override(line: dict, options: list[str]) -> str:
    override = line.get("expense_type_override")
    return override if isinstance(override, str) and override in options else ""


def _transaction_type(line: dict, match: dict, options: list[str], memory: dict[str, str]) -> str:
    """A vendor guess supplies a category only. It never declares a receipt missing."""
    if override := _expense_type_override(line, options):
        return override
    if match.get("best_receipt"):
        return _line_expense_type(match, options)
    saved = match.get("suggested_expense_type")
    if saved in options:
        return saved
    if match.get("review_receipts") or match.get("mixed_vendor"):
        return ""
    return vendor_expense_type(line.get("merchant_name"), options, memory)


def _transaction_description(line: dict, match: dict) -> str:
    override = line.get("description_override")
    if isinstance(override, str):
        return valid_rich_description(override)
    if match.get("best_receipt"):
        return valid_rich_description(match.get("rich_description"))
    if line.get("expense_type_override") in (None, "", match.get("suggested_expense_type")):
        return valid_rich_description(match.get("inferred_description"))
    return ""


def _can_use_history(line: dict, match: dict) -> bool:
    return (
        not line.get("manual_kind") and not line.get("expense_type_override")
        and not match.get("best_receipt") and not match.get("review_receipts")
        and not match.get("category_edited") and not match.get("discarded_receipt")
        and match.get("reason") != "Rejected by user."
    )


def _history_details(history, line, match, options):
    """Resolve the same editable estimate for review, readiness and Oracle."""
    if not _can_use_history(line, match):
        return match
    if match.get("from_history"):
        match = {k: v for k, v in match.items() if k not in (
            "from_history", "suggested_expense_type", "category_reason", "inferred_description",
        )}
    if hint := history.suggest(line, options):
        return {**match, **hint, "from_history": True}
    if history.mixed(line):
        return {**match, "suggested_expense_type": "", "mixed_vendor": True,
                "category_reason": "This vendor has several purchase types. Check the receipt or choose the type."}
    return match


def _manual_match_line(entry: ManualExpense) -> dict[str, Any]:
    return {
        "line_id": entry.matching_id, "transaction_date": entry.date, "merchant_name": entry.merchant,
        "manual_kind": entry.kind, "manual_report_id": entry.report_id,
        "expense_type": entry.expense_type,
        # Mileage's reimbursement estimate is not a receipt amount.
        **({"amount": entry.amount, "currency": entry.currency} if entry.kind == "cash"
           else {"miles": float(entry.miles)}),
    }


def _manual_description(entry: ManualExpense) -> str:
    purpose = " ".join(entry.description.split())
    detail = f"{entry.miles} miles" if entry.kind == "mileage" else entry.merchant
    if detail and detail.casefold() not in purpose.casefold():
        return valid_rich_description(f"{purpose} ({detail})") or entry.description
    return entry.description


def _suggestion_details(match: dict, options: list[str]) -> dict[str, str]:
    """Validate provisional fields separately from details eligible for submission."""
    details = match.get("suggestion_details")
    if not isinstance(details, dict) or match.get("best_receipt") or _receipt_missing_marked(match.get("reason")):
        return {}
    path = details.get("source_file")
    paths = match.get("review_receipts")
    if not isinstance(path, str) or not path or not isinstance(paths, list) or path not in paths:
        return {}
    result = {"source_file": path}
    if (category := details.get("suggested_expense_type")) in options:
        result["suggested_expense_type"] = category
    if reason := valid_rich_description(details.get("category_reason")):
        result["category_reason"] = reason
    if description := valid_rich_description(details.get("rich_description")):
        result["rich_description"] = description
    return result


def _approved_receipt_match(match: dict, approval: dict) -> dict:
    if _receipt_missing_marked(match.get("reason")) or approval_matches_receipt(match, approval):
        return match
    return {}


@dataclass
class DashboardStats:
    total_transactions: int = 0
    total_receipts: int = 0
    not_assessed: int = 0
    needs_receipt: int = 0
    needs_review: int = 0
    ready: int = 0
    auto_match_line_ids: list[str] = field(default_factory=list)
    expense_details_line_ids: list[str] = field(default_factory=list)

    @property
    def needs_expense_type(self) -> int:
        return len(self.expense_details_line_ids)


@dataclass(frozen=True)
class DashboardImpact:
    lines_this_month: int
    lines_all_time: int
    reports_this_month: int
    reports_all_time: int

    @property
    def minutes_this_month(self) -> int:
        return _estimate_impact_minutes(self.lines_this_month, self.reports_this_month)

    @property
    def minutes_all_time(self) -> int:
        return _estimate_impact_minutes(self.lines_all_time, self.reports_all_time)


@dataclass
class TransactionRow:
    line_id: str = ""
    merchant: str = ""
    date: str = ""
    amount: str = ""
    currency: str = ""
    scrape_issue: str = ""
    match_status: str = "not_scanned"  # high | medium | low | unmatched | not_scanned
    match_confidence: float = 0.0
    match_reason: str = ""
    translated_merchant_name: str = ""
    matched_receipt: str = ""
    has_rejections: bool = False
    receipt_unavailable: bool = False
    receipt_missing: bool = False
    expense_type: str = ""
    category_reason: str = ""
    rich_description: str = ""
    description_overridden: bool = False
    approved: bool = False
    auto_match_eligible: bool = False
    report_id: str = ""
    report_name: str = ""
    review_receipts: tuple[str, ...] = ()
    review_receipt_scores: dict[str, int] = field(default_factory=dict)
    suggestion_scores: dict[str, int] = field(default_factory=dict)
    suggestion_reasons: dict[str, str] = field(default_factory=dict)
    suggestion_details: dict[str, str] = field(default_factory=dict)
    manual_draft: ManualExpense | None = None


@dataclass
class ReceiptDoc:
    source_file: str = ""
    filename: str = ""
    vendor: str = ""
    date: str = ""
    photo_taken_date: str = ""
    currency: str = ""
    total: str = ""
    confidence: float = 0.0
    notes: str = ""
    rotation: int = 0
    is_image: bool = True
    used: bool = False
    used_by_line_ids: list[str] = field(default_factory=list)
    matched: bool = False
    matched_line_ids: list[str] = field(default_factory=list)
    available: bool = True
    analyzed: bool = True
    rescan_pending: bool = False
    date_added: str = ""
    raw_analysis: dict = field(default_factory=dict)

    @property
    def currency_symbol(self) -> str:
        return "$" if self.raw_analysis.get("currency_symbol") == "$" else ""

    @property
    def display_total(self) -> str:
        if not self.total:
            return ""
        return f"{self.currency} {self.total}" if self.currency else f"{self.currency_symbol}{self.total}"

    @property
    def scannable(self) -> bool:
        return self.available and not self.used

    @property
    def vendor_english(self) -> str:
        return english_translation(self.vendor, self.raw_analysis.get("vendor_english"))

    @property
    def display_vendor(self) -> str:
        return self.vendor_english or self.vendor

    @property
    def display_date(self) -> str:
        return self.date or _partial_date_label(self.raw_analysis)


@dataclass
class MatchReviewItem:
    transaction: TransactionRow
    receipt: ReceiptDoc | None = None
    alternatives: list[ReceiptDoc] = field(default_factory=list)

    @property
    def display_receipt(self) -> ReceiptDoc | None:
        """A preview can be shown without granting a link or approval."""
        return self.receipt or (self.alternatives[0] if self.alternatives else None)

    @property
    def suggestion_score(self) -> int | None:
        if self.receipt or not self.alternatives:
            return None
        return self.transaction.suggestion_scores.get(self.alternatives[0].source_file)

    @property
    def display_status(self) -> str:
        score = self.suggestion_score
        return confidence_level(score / 100) if score is not None else self.transaction.match_status

    @property
    def review_score(self) -> int | None:
        scores = self.transaction.review_receipt_scores
        return max((scores[doc.source_file] for doc in self.alternatives if doc.source_file in scores), default=None)


@dataclass
class ExpenseReportGroup:
    id: str = ""
    name: str = ""
    created_at: str = ""
    line_ids: list[str] = field(default_factory=list)


@dataclass
class AttentionItem:
    line_id: str = ""
    merchant: str = ""
    date: str = ""
    amount: str = ""
    currency: str = ""
    issue: str = ""


@dataclass
class ReportReadiness:
    ready: bool = False
    submittable: bool = False
    total_lines: int = 0
    submittable_lines: int = 0
    matched: int = 0
    approved: int = 0
    classified: int = 0
    with_receipt: int = 0
    receipt_missing_marked: int = 0
    needs_fix: int = 0
    needs_fix_line_ids: list[str] = field(default_factory=list)
    no_receipt_line_ids: list[str] = field(default_factory=list)
    pending_payment_line_ids: list[str] = field(default_factory=list)
    missing_justification: int = 0
    missing_justification_line_ids: list[str] = field(default_factory=list)
    attention_items: list[AttentionItem] = field(default_factory=list)
    submission_status: str = "Not submitted"


def _valid_manual_day(day: str) -> bool:
    try:
        return date.fromisoformat(day).isoformat() == day
    except ValueError:
        return False


def confidence_level(c: float) -> str:
    if c >= 0.85:
        return "high"
    if c >= 0.60:
        return "medium"
    return "low"


def _float_safe(val: Any, default: float = 0.0) -> float:
    try:
        return float(val) if val is not None else default
    except (TypeError, ValueError):
        return default


def _partial_date_label(scan: dict) -> str:
    if key := scan.get("date_month_day"):
        try:
            day = date.fromisoformat(f"2000-{key}")
        except ValueError:
            return ""
        return day.strftime("%b ") + str(day.day)
    return ""


def purchase_date_review_message(scan: dict) -> str:
    if scan.get("date_basis") == "filename":
        return "Date suggested by the filename. Check the original before accepting."
    if scan.get("date_basis") == "screenshot_year":
        return "The year was estimated from the screenshot filename. Confirm the date."
    if scan.get("date_basis") == "photo_year":
        return "The receipt omits the year. Confirm the year suggested by the photo date."
    if scan.get("date_basis") == "photo_order":
        return "The photo date helped distinguish day from month. Confirm the date order."
    if scan.get("date_basis") == "payment_stamp":
        return "Two close-up readings agree on the payment date. Check the original."
    if scan.get("date_month_day") and not scan.get("receipt_date"):
        return "The receipt shows the month and day. Enter the full date to confirm the year."
    if scan.get("date_basis") == "hotel_bill":
        return "The bill date agrees with checkout. Confirm when the card was charged."
    if scan.get("date_basis") == "hotel_checkout":
        return "Using checkout as a suggested date. Confirm when the card was charged."
    if scan.get("date_basis") == "ride":
        return "The document shows the ride date. Confirm when you paid."
    if scan.get("date_basis") == "invoice":
        return "The document shows the invoice date. Confirm when you paid."
    if scan.get("date_basis") == "document":
        return "The document shows a date without a payment label. Confirm when you paid."
    if scan.get("date_from_enhanced_ocr"):
        return "Two sharpened views agreed on the date. Please check the original."
    return "Confirm the transcribed purchase date"


def _receipt_scan_outcome(parsed: dict[str, Any]) -> tuple[str, bool]:
    vendor = parsed.get("vendor")
    amount = _float_safe(str(parsed.get("total_amount")), math.nan)
    fields = {
        "merchant": " ".join(vendor.split())[:160] if isinstance(vendor, str) else "",
        "purchase date": str(parsed.get("receipt_date") or "").strip(),
        "total": f"{amount:.2f}" if math.isfinite(amount) else "",
        "currency": str(parsed.get("currency") or "").strip(),
    }
    missing = [label for label, value in fields.items() if not value]
    if not fields["purchase date"] and (partial := _partial_date_label(parsed)):
        fields["purchase date"] = partial + " (year unknown)"
        missing.remove("purchase date")
        missing.append("year")
    conflicts = receipt_scan_conflicts(parsed)
    dollar_unconfirmed = not fields["currency"] and parsed.get("currency_symbol") == "$"
    if fields["total"] and fields["currency"]:
        fields["total"] += f" {fields['currency']}"
        del fields["currency"]
    elif fields["total"] and dollar_unconfirmed:
        fields["total"] = f"${fields['total']}"
    details = [f"{label.capitalize()}: {value}" for label, value in fields.items() if value]
    if not fields["purchase date"] and parsed.get("filename_date"):
        details.append(f"Date suggested by filename: {parsed['filename_date']}")
    if not fields["purchase date"] and (capture_day := parsed.get("photo_taken_date")):
        details.append(f"Photo taken: {capture_day} (not purchase date)")
    if missing:
        not_found = [label for label in missing if label not in conflicts and (label != "currency" or not dollar_unconfirmed)]
        if not_found:
            details.append(f"Not found: {', '.join(not_found)}")
        if dollar_unconfirmed:
            details.append("Currency unconfirmed ($)")
    if parsed.get("items_incomplete"):
        details.append("Shorter on-device scan, check purchased items")
    if parsed.get("currency_inferred"):
        details.append("Confirm currency inferred from printed locations")
    if parsed.get("date_source") == "transcription_unverified":
        details.append(purchase_date_review_message(parsed))
    if parsed.get("transaction_canceled"):
        details.append("Marked canceled. Check whether a charge posted before linking.")
    if parsed.get("total_reconciled"):
        details.append("Confirm tipped total recovered from printed amounts")
    if parsed.get("total_from_closeup"):
        details.append("Confirm the total and currency read from the close-up.")
    if conflicts:
        details.append(f"Conflicting evidence: {', '.join(conflicts)}")
    filename = " ".join(Path(parsed["source_file"]).name.split())
    requires_review = bool(missing or conflicts or parsed.get("transaction_canceled")
                           or parsed.get("currency_inferred") or parsed.get("total_reconciled") or parsed.get("total_from_closeup")
                           or parsed.get("date_source") == "transcription_unverified" or parsed.get("items_incomplete"))
    prefix = "REVIEW REQUIRED: " if requires_review else ""
    return f"{prefix}Scanned {filename}: {'; '.join(details)}", requires_review


_USER_MARKED_RECEIPT_MISSING = "Marked as receipt missing by user."


def _receipt_missing_marked(reason: object) -> bool:
    return reason in (_USER_MARKED_RECEIPT_MISSING, "Receipt missing (manually marked).")


def _receipt_file_exists(path: object) -> bool:
    if not isinstance(path, str) or not path:
        return False
    try:
        return Path(path).expanduser().is_file()
    except PermissionError:
        return False


def _saved_date_evidence(analysis: dict, path: str, taken: str, *, for_matching: bool = False) -> dict:
    """Use legacy transcriptions in Documents and matching without changing the saved scan."""
    if not analysis:
        return analysis
    if not analysis.get("transaction_canceled") and shows_cancellation("", analysis.get("purchase_facts")):
        analysis = {**analysis, "transaction_canceled": True}
    if analysis.get("date_source") not in (None, "", "unresolved") or any(analysis.get(k) for k in (
        "receipt_date", "transaction_date", "date_edited", "date_month_day", "incomplete_pages",
    )):
        return analysis
    if path and not analysis.get("transaction_canceled"):
        from local_receipts import with_saved_document_date

        suggested = with_saved_document_date(Path(path).expanduser(), analysis, for_matching=for_matching)
        if suggested.get("receipt_date"):
            return suggested
    if (analysis.get("date_source") or not analysis.get("vendor") or not analysis.get("printed_date")
            or analysis.get("total_amount") is None):
        return analysis
    hint = contextual_date_fields(analysis["printed_date"], "", filename=Path(path).name, capture=taken)
    if hint:
        return {**analysis, **hint, "transaction_date": hint.get("receipt_date")}
    return analysis


def _receipt_analysis_with_taken_date(analysis: dict[str, Any], path: str) -> dict[str, Any]:
    taken = ""
    if not (analysis.get("receipt_date") or analysis.get("transaction_date")):
        taken = photo_taken_date(Path(path).expanduser())
    analysis = _saved_date_evidence(analysis, path, taken, for_matching=True)
    if taken and not analysis.get("receipt_date"):
        return {**analysis, "photo_taken_date": taken}
    if "photo_taken_date" in analysis:
        return {key: value for key, value in analysis.items() if key != "photo_taken_date"}
    return analysis


def _protected_receipt_lines(
    matches: dict[str, dict[str, Any]], approved: dict[str, dict[str, Any]],
) -> set[str]:
    return {lid for lid, approval in approved.items()
            if approval_matches_receipt(matches.get(lid, {}), approval) and _receipt_file_exists(approval.get("source_file"))} | {
        lid for lid, match in matches.items() if _receipt_missing_marked(match.get("reason"))
    }


def _auto_match_eligible(has_receipt: bool, reason: object) -> bool:
    return not has_receipt and not _receipt_missing_marked(reason)


def _record_receipt_review(
    matches: dict[str, dict[str, Any]], line_id: str, row: dict[str, Any], assessment_key: str,
) -> None:
    current = matches.get(line_id, {})
    if _receipt_file_exists(current.get("best_receipt")) or current.get("reason") == "Rejected by user.":
        return
    for key in ("review_receipt_scores", "suggestion_scores", "suggestion_reasons", "suggestion_details"):
        current.pop(key, None)
    paths = row.get("review_receipts")
    if paths:
        matches[line_id] = {
            **current, "best_receipt": None, "confidence": 0.0, "decision": "review",
            "reason": row["reasoning"], "review_receipts": paths, "receipt_assessment": assessment_key,
            "possible_split": bool(row.get("possible_split")),
        }
    elif current.get("best_receipt"):
        return  # Keep the explicit unavailable-original warning.
    else:
        matches[line_id] = {
            "best_receipt": None, "confidence": 0.0, "decision": "no_match",
            "reason": row["reasoning"], "receipt_assessment": assessment_key,
        }


def _receipt_assessment_key(analyses: list[dict[str, Any]]) -> str:
    # A no-match result only applies to the scan data that was checked.
    return sha256(json.dumps(analyses, sort_keys=True).encode("utf-8")).hexdigest()


def _with_document_vendor(receipt: dict) -> dict:
    source = str(receipt.get("source_file") or "")
    if missing_seller(receipt.get("vendor")) and source.lower().endswith(".pdf"):
        from local_receipts import recover_ride_vendor

        receipt = dict(receipt)
        recover_ride_vendor(Path(source).expanduser(), receipt)
    return receipt


def _scan_identity(receipt: dict) -> str:
    receipt = _with_document_vendor(receipt)
    # Notes, item display, translations and provider changes do not change settlement evidence.
    fields = (
        "source_file", "vendor", "receipt_date", "transaction_date", "total_amount", "matched_amount",
        "currency", "card_charged_amount", "card_charged_currency", "card_payments", "merchant_location",
        "card_charge_conflict", "currency_conflict", "total_amount_conflict", "incomplete_pages", "vendor_from_header",
    )
    # Preserve existing rejection identities for unaltered scans.
    fields += tuple(k for k in ("currency_inferred", "total_reconciled", "equal_payment_hint", "same_card_payment_total",
                                "transaction_canceled", "date_month_day", "trip_miles") if receipt.get(k))
    return _receipt_assessment_key([{key: receipt.get(key) for key in fields}])


def _pair_identity(line: dict, receipt: dict) -> str:
    # Includes the card line's amount and currency, so rejecting a fare leaves its tip available.
    return sha256(json.dumps([credit_transaction_key(line), _scan_identity(receipt)]).encode()).hexdigest()


def _automatic_match(receipt_path: str, confidence: float, reason: str, row: dict[str, Any]) -> dict[str, Any]:
    return {
        "best_receipt": receipt_path, "confidence": confidence, "reason": reason, "auto_matched": True,
        **payment_reference(row),
    }


def _record_ai_match(
    matches: dict[str, dict[str, Any]], line_id: str, result: dict[str, Any], assessment_key: str,
) -> None:
    paths = matches.get(line_id, {}).get("review_receipts")
    match = dict(result)
    if match.get("best_receipt"):
        match["auto_matched"] = True
    else:
        match["receipt_assessment"] = assessment_key
        if paths and matches[line_id].get("possible_split"):
            match.update(reason=matches[line_id]["reason"], decision="review", possible_split=True,
                         review_receipts=list(dict.fromkeys([*paths, *match.get("review_receipts", [])])))
        elif paths and "review_receipts" not in match:
            match["review_receipts"] = paths
    matches[line_id] = match


def _existing_split_matches(
    analyses: list[dict[str, Any]], matches: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    split_paths = {
        str(receipt.get("source_file") or "").strip() for receipt in analyses if separate_card_payments(receipt)
    }
    return {
        lid: match for lid, match in matches.items()
        if _float_safe(match.get("confidence")) >= 0.60
        and (match.get("receipt_payment") or match.get("best_receipt") in split_paths)
    }


def _exclude_receipt_paths(
    matches: dict[str, dict[str, Any]], exclude: Callable[[str], bool], *, reason: str,
) -> bool:
    changed = False
    for lid, match in matches.items():
        if exclude(str(match.get("best_receipt") or "")):
            matches[lid] = {
                "best_receipt": None, "confidence": 0.0,
                "reason": reason,
            }
            changed = True
            continue
        paths = match.get("review_receipts")
        if not isinstance(paths, list):
            continue
        active_paths = [path for path in paths if isinstance(path, str) and not exclude(path)]
        if active_paths == paths:
            continue
        changed = True
        match.pop("receipt_assessment", None)
        details = match.get("suggestion_details")
        if isinstance(details, dict) and details.get("source_file") not in active_paths:
            match.pop("suggestion_details")
        for key in ("review_receipt_scores", "suggestion_scores", "suggestion_reasons"):
            scores = match.pop(key, None)
            if active_paths and isinstance(scores, dict):
                match[key] = {path: scores[path] for path in active_paths if path in scores}
        if active_paths:
            match["review_receipts"] = active_paths
        else:
            match.pop("review_receipts")
    return changed


def _exclude_archived_matches(matches: dict[str, dict[str, Any]], inactive: Callable[[str], bool]) -> None:
    _exclude_receipt_paths(matches, inactive, reason="The previously matched receipt was archived.")


_PENDING_RECEIPT_RESCANS = "pending_receipt_rescans"
_REMOVED_RECEIPT_PATHS = "removed_receipt_paths"
_RECEIPT_IMPORTS_DIR = "receipt-imports"


def _receipt_state_paths(state: dict[str, Any], key: str) -> list[str]:
    paths = state.get(key, [])
    if not isinstance(paths, list):
        from web.activity_log import activity_log
        activity_log.emit("warning", f"The saved receipt library has an invalid {key} list.")
        return []
    return list(dict.fromkeys(p.strip() for p in paths if isinstance(p, str) and p.strip()))


def _removed_receipt_keys(state: dict[str, Any]) -> set[str]:
    return {receipt_path_key(path) for path in _receipt_state_paths(state, _REMOVED_RECEIPT_PATHS)}


def _missing_receipt_notice(count: int) -> str:
    if count == 1:
        return "1 original receipt file is unavailable."
    return f"{count} original receipt files are unavailable."


def _missing_receipt_result(count: int) -> dict[str, Any]:
    return {"notice": _missing_receipt_notice(count), "unavailable_receipt_count": count} if count else {}


def _preserved_receipt_sources(report: dict[str, Any]) -> set[str]:
    return {
        path for receipt in report.get("receipts", [])
        if isinstance(receipt, dict) and receipt.get("archive_file")
        and isinstance(path := receipt.get("source_file"), str)
    }


def _history_receipt_overlap_count(lines: list[dict[str, Any]], history: list[dict[str, Any]]) -> int:
    active = Counter(map(credit_transaction_key, lines))
    archived: Counter[tuple[str, ...]] = Counter()
    with_receipts: set[tuple[str, ...]] = set()
    for report in history:
        preserved = _preserved_receipt_sources(report)
        for expense in report.get("expenses", []):
            if (
                not isinstance(expense, dict) or expense.get("kind") != "credit_card"
                or not isinstance(raw := expense.get("raw_line"), dict)
            ):
                continue
            key = credit_transaction_key(raw)
            if not (key[0] and key[1] and key[3]):
                continue
            archived[key] += 1
            sources = expense.get("receipt_sources")
            if isinstance(sources, list) and any(isinstance(path, str) and path in preserved for path in sources):
                with_receipts.add(key)
    return sum(active[key] == archived[key] == 1 for key in with_receipts)


class ExpenseService:
    def __init__(self, app_dir: Path | None = None):
        self.app_dir = app_dir or APP_DIR
        self._scan_rotations: dict[str, int] = {}
        self._state_lock = threading.Lock()
        self._settings_lock = threading.Lock()
        self.history = ReportHistoryStore(self.app_dir)
        self.vendor_memory = VendorMemoryStore(self.app_dir)
        self.manual_expenses = ManualExpenseStore(self.app_dir)

    def _update_state_json(self, updater: Callable[[dict], None]) -> None:
        """Thread-safe read-modify-write of state.json using atomic writes."""
        state_path = self.app_dir / "state.json"
        with self._state_lock:
            state = load_receipt_state(self.app_dir)
            updater(state)
            atomic_write_json(state_path, state, indent=2, ensure_ascii=False)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def _matching_lines(self) -> list[dict[str, Any]]:
        lines, _ = load_expense_lines_cache(self.app_dir)
        lines.extend(map(_manual_match_line, self.list_submission_manual_drafts("")))
        return lines

    def _transaction_line(self, lines: list[dict[str, Any]], line_id: str) -> dict[str, Any] | None:
        if line_id.startswith(MANUAL_MATCH_PREFIX):
            for draft in self.list_submission_manual_drafts(""):
                if draft.matching_id == line_id:
                    return _manual_match_line(draft)
            return None
        return next((row for row in lines if row.get("line_id") == line_id), None)

    def get_transactions(self, *, include_manual: bool = False) -> list[TransactionRow]:
        lines, _ = load_expense_lines_cache(self.app_dir)
        drafts = {entry.matching_id: entry for entry in self.list_submission_manual_drafts("")} if include_manual else {}
        lines.extend(map(_manual_match_line, drafts.values()))
        inactive = inactive_receipt_filter(self.app_dir)
        settings = self._load_settings_raw()
        rejected = load_receipt_state(self.app_dir).get("rejected_receipts") or {}
        options = _clean_expense_type_options(settings.get("portal_expense_types"))
        matches, approved, issues = self._resolved_receipt_links(lines, options, inactive=inactive)
        history = self._purchase_history()
        vendor_types = history.legacy(load_vendor_expense_types_flat(self.app_dir))
        grouped_map = self.get_grouped_line_ids()
        report_groups = {g.id: g.name for g in self.get_expense_report_groups()}

        rows: list[TransactionRow] = []
        for line in lines:
            lid = str(line.get("line_id", "")).strip()
            if not lid:
                continue
            m = matches.get(lid, {})
            conf = _float_safe(m.get("confidence"))
            best = str(m.get("best_receipt") or "").strip()
            has_file = _receipt_file_exists(best)
            reason = str(m.get("reason", "")).strip()
            receipt_missing = _receipt_missing_marked(m.get("reason"))
            approval = approved.get(lid, {})
            checked = (
                bool(best or m.get("receipt_assessment") or m.get("review_receipts"))
                or m.get("decision") in ("review", "no_match")
                or reason == "Rejected by user." or _receipt_missing_marked(reason)
            )
            status = confidence_level(conf) if has_file else ("unmatched" if checked else "not_scanned")

            merchant = str(line.get("merchant_name", "")).strip()
            m = _history_details(history, line, m, options)
            etype = _transaction_type(line, m, options, vendor_types)
            category_reason = m.get("category_reason", "")
            if _expense_type_override(line, options) or m.get("category_edited"):
                category_reason = "Your choice for this transaction."
            elif etype and not category_reason:
                category_reason = ("Suggested from the linked receipt and charge." if has_file
                                   else "Estimated from the card descriptor or saved vendor type.")
            if best and not has_file:
                etype = _expense_type_override(line, options)
            description = _transaction_description(line, m if not best or has_file else {})

            rid = grouped_map.get(lid, "")
            draft = drafts.get(lid)
            if draft:
                rid = draft.report_id if draft.report_id in report_groups else ""
                etype = "Mileage" if draft.kind == "mileage" else draft.expense_type
                description = description or _manual_description(draft)
            rname = report_groups.get(rid, "") if rid else ""
            raw_candidates = m.get("review_receipts")
            candidates = tuple(p for p in raw_candidates if isinstance(p, str)) if isinstance(raw_candidates, list) else ()
            raw_scores = m.get("review_receipt_scores")
            scores = {
                p: score for p in candidates
                if type(score := raw_scores.get(p)) is int and 0 <= score <= 100
            } if isinstance(raw_scores, dict) and not best else {}

            suggestions = m.get("suggestion_scores")
            hints = m.get("suggestion_reasons")
            rows.append(TransactionRow(
                line_id=lid,
                merchant=(draft.merchant or "Mileage") if draft else merchant,
                date=str(line.get("transaction_date", "")).strip(),
                amount=draft.amount if draft else str(line.get("amount", "")).strip(),
                currency=draft.currency if draft else str(line.get("currency") or "").strip(),
                scrape_issue=line.get("scrape_issue", ""),
                match_status=status,
                match_confidence=conf if has_file else 0.0,
                match_reason=issues.get(lid, reason),
                translated_merchant_name=str(m.get("translated_merchant_name") or "").strip(),
                matched_receipt=best,
                has_rejections=lid in rejected,
                receipt_unavailable=bool(best and not has_file),
                receipt_missing=receipt_missing,
                expense_type=etype, category_reason=category_reason,
                rich_description=description,
                description_overridden=isinstance(line.get("description_override"), str),
                approved=(
                    approval.get("receipt_missing") is True if receipt_missing
                    else has_file and approval_matches_receipt(m, approval)
                ),
                auto_match_eligible=_auto_match_eligible(has_file, m.get("reason")),
                report_id=rid,
                report_name=rname,
                review_receipts=candidates,
                review_receipt_scores=scores,
                suggestion_scores={p: s for p in candidates if type(s := suggestions.get(p)) is int and 0 <= s <= 100}
                if isinstance(suggestions, dict) and not best else {},
                suggestion_reasons={p: s for p in candidates if isinstance(s := hints.get(p), str)}
                if isinstance(hints, dict) and not best else {},
                suggestion_details=_suggestion_details(m, options),
                manual_draft=draft,
            ))
        return rows

    def get_usd_transaction_amounts(self, line_ids: set[str]) -> dict[str, Decimal | None]:
        """Return each line's posted USD amount, or None if unavailable."""
        if not line_ids:
            return {}

        lines, _ = load_expense_lines_cache(self.app_dir)
        amounts: dict[str, Decimal | None] = dict.fromkeys(line_ids)
        for line in lines:
            lid = str(line.get("line_id", "")).strip()
            if lid in line_ids and str(line.get("currency") or "").strip().upper() == "USD":
                if parsed := parse_transaction_amount(str(line.get("amount", "")), "USD"):
                    amounts[lid] = parsed[0]
        return amounts

    def _get_valid_line_ids(self) -> set[str]:
        """Return the set of line_ids that currently exist in the transaction cache."""
        lines, _ = load_expense_lines_cache(self.app_dir)
        return {
            str(row.get("line_id", "")).strip()
            for row in lines
            if str(row.get("line_id", "")).strip()
        }

    def _get_used_receipt_map(self) -> dict[str, list[str]]:
        """Return recorded attachments even if their Oracle transactions were refreshed away."""
        usage: dict[str, list[str]] = {}
        for sf, block in load_submitted_receipts(self.app_dir).items():
            lid = str(block.get("line_id") or "").strip()
            if sf.strip() and lid:
                usage.setdefault(receipt_path_key(sf), []).append(lid)
        if usage:
            for path in reusable_history_receipt_keys(self.app_dir):
                usage.pop(path, None)
        return usage

    @staticmethod
    def _file_date_added(path_str: str) -> str:
        try:
            ts = Path(path_str).stat().st_mtime
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        except Exception:
            return ""

    def _get_matched_receipt_map(self, inactive: Callable[[str], bool]) -> dict[str, list[str]]:
        """Return {receipt_source_file: [line_id, ...]} for receipts matched to expense lines.

        Only includes active Oracle lines and manual drafts.
        """
        lines, _ = load_expense_lines_cache(self.app_dir)
        matches, _, _ = self._resolved_receipt_links(lines, self.get_portal_expense_types(), inactive=inactive)
        valid_ids = {str(line.get("line_id") or "").strip() for line in lines}
        match_map: dict[str, list[str]] = {}
        for lid, block in matches.items():
            if lid not in valid_ids and not lid.startswith(MANUAL_MATCH_PREFIX):
                continue
            best = str((block or {}).get("best_receipt") or "").strip()
            if best:
                match_map.setdefault(best, []).append(lid)
        return match_map

    def _active_receipt_links(
        self, inactive: Callable[[str], bool] | None = None, *, checking: set[str] | None = None,
        include_manual: bool = True,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        inactive = inactive or inactive_receipt_filter(self.app_dir)
        matches = load_receipt_line_matches(self.app_dir, inactive_receipt=inactive)
        _exclude_archived_matches(matches, inactive)
        # Prior approvals still reserve their files for other transactions.
        # When checking a row itself, protect only the link visible in Matching.
        approved = {
            lid: approval for lid, approval in load_approved_matches(self.app_dir).items()
            if not inactive(str(approval.get("source_file") or ""))
            and (
                _receipt_missing_marked(matches.get(lid, {}).get("reason"))
                if approval.get("receipt_missing") is True
                else (not checking or lid not in checking or approval_matches_receipt(matches.get(lid, {}), approval))
            )
        }
        draft_keys = {lid for lid in matches.keys() | approved.keys() if lid.startswith(MANUAL_MATCH_PREFIX)}
        if draft_keys:
            try:
                current = {draft.matching_id for draft in self.list_submission_manual_drafts("")} if include_manual else set()
            except (OSError, ValueError) as exc:
                # Keep reservations if the draft store cannot be verified.
                logging.getLogger(__name__).warning("Could not verify manual receipt links: %s", exc)
            else:
                for lid in draft_keys - current:
                    matches.pop(lid, None)
                    approved.pop(lid, None)
        # An unapproved pair must compete for its slots again on every read.
        for lid, match in matches.items():
            if (match.get("auto_matched") and is_paired_payment(match)
                    and not approval_matches_receipt(match, approved.get(lid, {}))):
                match.pop("receipt_payment")
                match.update(best_receipt=None, confidence=0.0)
        return matches, approved

    def _resolved_receipt_links(
        self, lines: list[dict], options: list[str], *, inactive: Callable[[str], bool] | None = None,
    ) -> tuple[dict[str, dict], dict[str, dict], dict[str, str]]:
        """Resolve the leading receipt once for Matching, approval and Submit, without writing on read."""
        inactive = inactive or inactive_receipt_filter(self.app_dir)
        matches, approved = self._active_receipt_links(inactive)
        proposals: dict[str, dict] = {}
        issues: dict[str, str] = {}
        if not any(m.get("review_receipts") and not m.get("best_receipt") for m in matches.values()):
            return matches, approved, issues
        state = self._read_receipt_library()
        library = self._receipt_library(inactive, state=state, for_work=True)
        scans = [row for row in library.values() if row is not None]
        reserved = receipt_reservations(scans, approved, matches, include_low_confidence=True)
        rejected = state.get("rejected_receipts") or {}
        pair_candidates = {}
        for line in lines:
            if line.get("manual_kind"):
                continue  # A draft's unresolved suggestions are review only.
            lid = str(line.get("line_id") or "").strip()
            match = matches.get(lid, {})
            paths = match.get("review_receipts")
            if not isinstance(paths, list) or not paths or match.get("best_receipt"):
                continue
            if not lid or _receipt_missing_marked(match.get("reason")):
                continue
            path = next((p for p in paths if isinstance(p, str) and p in library and _receipt_file_exists(p)), "")
            scan = library.get(path)
            if not scan:
                issues[lid] = "Suggested receipt unavailable. Choose another original or rescan it."
                continue
            if (match.get("reason") == "Rejected by user." or _pair_identity(line, scan) in rejected.get(lid, ())
                    or lid in approved):
                issues[lid] = "Check the previous receipt decision in Matching."
                continue
            details = _suggestion_details(match, options)
            if details.pop("source_file", None) != path:
                details = {}
            # Keep the visible type in the report counts even if a payment needs review.
            if category := details.get("suggested_expense_type"):
                match["suggested_expense_type"] = category
            elif match.get("suggested_expense_type") in options:
                details["suggested_expense_type"] = match["suggested_expense_type"]
            alternatives = tuple(
                other for p in paths if isinstance(p, str) and p != path
                and (other := library.get(p)) and _receipt_file_exists(p)
                and _pair_identity(line, other) not in rejected.get(lid, ())
            )
            if scan.get("verified_pair") and not any(competing_payment(line, other) for other in alternatives):
                pair_candidates[lid] = {**match, **details}
            payment, issue = review_payment(line, scan, match, alternatives=alternatives)
            if issue:
                issues[lid] = issue
                continue
            if payment_is_reserved(reserved, path, payment):
                issues[lid] = "This payment is already linked to another transaction."
                continue
            hints = match.get("suggestion_reasons")
            reason = hints.get(path) if isinstance(hints, dict) else None
            proposals[lid] = {
                "best_receipt": path, "confidence": match["suggestion_scores"][path] / 100,
                "reason": reason or "Receipt amount and purchase date agree with this charge.",
                "auto_matched": True, **details,
                **({"receipt_payment": payment} if payment else {}),
            }

        # A single payment cannot be claimed by two transactions, even across reports.
        def payment_identity(proposal: dict) -> tuple[str, str | None]:
            path = proposal["best_receipt"]
            return library[path].get("document_text_hash") or path, proposal.get("receipt_payment")

        counts = Counter(payment_identity(p) for p in proposals.values())
        for lid, proposal in proposals.items():
            if counts[payment_identity(proposal)] > 1:
                issues[lid] = "Multiple transactions suggest the same payment. Choose the correct link."
            else:
                matches[lid] = proposal
        if pair_candidates:
            # Give the pair resolver only reviewed, active candidates and their approved siblings.
            eligible = {**pair_candidates, **{lid: matches[lid] for lid in approved if lid in matches}}
            paired = verified_pair_proposals(
                lines, scans, eligible, approved, reserved, self.get_grouped_line_ids(), options,
            )
            for lid, proposal in paired.items():
                matches[lid] = {**pair_candidates[lid], **proposal}
                issues.pop(lid, None)
        return matches, approved, issues

    def _read_receipt_library(self) -> dict[str, Any]:
        try:
            return load_receipt_state(self.app_dir)
        except (OSError, ValueError) as exc:
            from web.activity_log import activity_log
            activity_log.emit("warning", f"Could not read the receipt library ({type(exc).__name__}).")
            return {}

    def _receipt_library(
        self, inactive: Callable[[str], bool], *, state: dict[str, Any] | None = None,
        analyses: list[dict[str, Any]] | None = None, for_work: bool = False,
    ) -> dict[str, dict[str, Any] | None]:
        state = self._read_receipt_library() if state is None else state
        analyses = load_analyses_snapshot(self.app_dir) if analyses is None else analyses
        registered = _receipt_state_paths(state, "receipt_paths")
        registered_keys = set(registered)
        excluded = _removed_receipt_keys(state)
        if for_work:
            excluded.update(self._get_used_receipt_map())
        managed = Path(receipt_path_key(str(self.app_dir / _RECEIPT_IMPORTS_DIR)))

        def visible(path: str) -> bool:
            return bool(path and not inactive(path) and (not excluded or receipt_path_key(path) not in excluded))

        # Managed imports are registered before scanning. Only older, external receipts
        # can legitimately live solely in the scan snapshot.
        library: dict[str, dict[str, Any] | None] = {
            path: _with_document_vendor(row) for row in analyses
            if visible(path := str(row.get("source_file") or "").strip())
            and (path in registered_keys or not Path(receipt_path_key(path)).is_relative_to(managed))
        }
        for path in registered:
            if path not in library and visible(path):
                library[path] = None
        return library

    def get_unavailable_receipt_files(self, *, inactive: Callable[[str], bool] | None = None) -> list[str]:
        """Return missing active originals, not receipts kept only in submitted History."""
        inactive = inactive or inactive_receipt_filter(self.app_dir)
        _, unavailable = self._matching_receipt_inputs(inactive)
        return unavailable

    def _matching_receipt_inputs(
        self, inactive: Callable[[str], bool],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        analyses, unavailable = [], []
        for path, row in self._receipt_library(inactive, for_work=True).items():
            if not _receipt_file_exists(path):
                unavailable.append(path)
            elif row is not None:
                analyses.append(_receipt_analysis_with_taken_date(row, path))
        return analyses, unavailable

    def get_receipts(self) -> list[ReceiptDoc]:
        inactive = inactive_receipt_filter(self.app_dir)
        usage_map = self._get_used_receipt_map()
        match_map = self._get_matched_receipt_map(inactive)
        state = self._read_receipt_library()
        pending_rescans = set(_receipt_state_paths(state, _PENDING_RECEIPT_RESCANS))
        docs: list[ReceiptDoc] = []
        for sf, scan in self._receipt_library(inactive, state=state).items():
            a = scan or {}
            available = _receipt_file_exists(sf)
            path = Path(sf).expanduser()
            taken = photo_taken_date(path) if available else ""
            a = _saved_date_evidence(a, sf, taken)
            # Display secondary clues without saving them as a verified date or seller.
            hints = filename_fields(a, sf)
            if hints.get("filename_date"):
                a = {**a, "receipt_date": hints["filename_date"], "date_basis": "filename",
                     "date_source": "transcription_unverified"}
            if hints and missing_seller(a.get("vendor")):
                a = {**a, "vendor": hints["filename_vendor"], "vendor_from_filename": True}
            used_by = usage_map.get(receipt_path_key(sf), []) if usage_map else []
            matched_lines = match_map.get(sf, [])
            total = a.get("total_amount")
            if total is None or total == "":
                total = a.get("matched_amount")
            docs.append(ReceiptDoc(
                source_file=sf,
                filename=Path(sf).name,
                vendor=str(a.get("vendor") or "").strip(),
                date=str(a.get("receipt_date") or "").strip(),
                photo_taken_date=taken,
                currency=str(a.get("currency") or "").strip(),
                total=str(total).strip() if total is not None else "",
                confidence=_float_safe(a.get("confidence")),
                notes=str(a.get("notes", "")).strip(),
                rotation=self._scan_rotations.get(sf, int(a.get("display_rotation_quarter_turns", 0) or 0)),
                is_image=path.suffix.lower() in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".tif", ".tiff"),
                available=available,
                analyzed=scan is not None,
                rescan_pending=available and not used_by and scan is not None and sf in pending_rescans,
                date_added=self._file_date_added(sf) if available else "",
                used=bool(used_by),
                used_by_line_ids=used_by,
                matched=bool(matched_lines),
                matched_line_ids=matched_lines,
                raw_analysis={k: v for k, v in a.items() if k != "source_file"},
            ))
        return docs

    def get_receipt_by_path(self, path: str) -> ReceiptDoc | None:
        for r in self.get_receipts():
            if r.source_file == path:
                return r
        return None

    def get_dashboard_stats(self) -> DashboardStats:
        matching_txns = self.get_transactions(include_manual=True)
        txns = [txn for txn in matching_txns if not txn.manual_draft]
        receipts = {doc.source_file: doc for doc in self.get_receipts() if doc.available}
        stats = DashboardStats(
            total_transactions=len(txns), total_receipts=len(receipts),
            auto_match_line_ids=[txn.line_id for txn in matching_txns if txn.auto_match_eligible],
        )
        if not txns:
            return stats

        inactive = inactive_receipt_filter(self.app_dir)
        matches, approved = self._active_receipt_links(inactive)
        eligible = {path for path, doc in receipts.items() if doc.scannable}
        assessment_key = (
            _receipt_assessment_key(self._matching_receipt_inputs(inactive)[0])
            if eligible and all(receipts[path].analyzed for path in eligible) else ""
        )
        for txn in txns:
            match = matches.get(txn.line_id, {})
            receipt = txn.matched_receipt
            checked = bool(assessment_key and match.get("receipt_assessment") == assessment_key)
            if not _receipt_missing_marked(txn.match_reason):
                if receipt and (receipt in receipts or Path(receipt).expanduser().is_file()):
                    if not txn.approved:
                        stats.needs_review += 1
                        continue
                elif any(path in eligible for path in txn.review_receipts) or (
                    checked and match.get("decision") == "review"
                ):
                    stats.needs_review += 1
                    continue
                else:
                    if receipt or (checked and match.get("decision") == "no_match"):
                        stats.needs_receipt += 1
                    else:
                        stats.not_assessed += 1
                    continue

            if not txn.expense_type:
                stats.expense_details_line_ids.append(txn.line_id)
            else:
                stats.ready += 1
        return stats

    def get_dashboard_impact(self) -> DashboardImpact:
        first_line_credit: dict[str, datetime] = {}
        first_report_credit: dict[str, datetime] = {}
        for report in self.history.list():
            if report.get("recovered"):
                continue
            report_id = report["report_id"]
            assisted_lines = []
            for expense in report["expenses"]:
                if expense["kind"] != "credit_card":
                    continue
                match = expense["match"]
                if match.get("auto_matched") is True and match.get("autofilled_for_report") == report_id:
                    assisted_lines.append(expense["id"])
            if not assisted_lines:
                continue
            submitted_at = datetime.fromisoformat(report["submitted_at"].replace("Z", "+00:00"))
            first_report_credit[report_id] = min(submitted_at, first_report_credit.get(report_id, submitted_at))
            for line_id in assisted_lines:
                first_line_credit[line_id] = min(submitted_at, first_line_credit.get(line_id, submitted_at))

        month = date.today().replace(day=1)

        def this_month(stamp: datetime) -> bool:
            return stamp.astimezone().date().replace(day=1) == month

        return DashboardImpact(
            lines_this_month=sum(this_month(stamp) for stamp in first_line_credit.values()),
            lines_all_time=len(first_line_credit),
            reports_this_month=sum(this_month(stamp) for stamp in first_report_credit.values()),
            reports_all_time=len(first_report_credit),
        )

    def get_match_review_queue(self) -> list[MatchReviewItem]:
        """Items sorted: unmatched first, then low confidence, then medium, then high."""
        txns = self.get_transactions(include_manual=True)
        receipts_by_path = {r.source_file: r for r in self.get_receipts() if r.available}

        items: list[MatchReviewItem] = []
        for t in txns:
            receipt = receipts_by_path.get(t.matched_receipt) if not t.receipt_unavailable else None
            alternatives = [
                receipts_by_path[path] for path in t.review_receipts
                if path in receipts_by_path and receipts_by_path[path].scannable
            ] if not (receipt or t.receipt_missing or t.receipt_unavailable) else []
            if not t.manual_draft and alternatives and alternatives[0].source_file == t.suggestion_details.get("source_file"):
                if not t.description_overridden:
                    t.rich_description = t.suggestion_details.get("rich_description", "")
                if not t.expense_type:
                    t.expense_type = t.suggestion_details.get("suggested_expense_type", "")
                    t.category_reason = t.suggestion_details.get("category_reason", "Based on the proposed receipt.")
            items.append(MatchReviewItem(transaction=t, receipt=receipt, alternatives=alternatives))

        order = {"not_scanned": 0, "unmatched": 1, "low": 2, "medium": 3, "high": 4}
        items.sort(key=lambda x: (order.get(x.transaction.match_status, 4), -x.transaction.match_confidence))
        return items

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def approve_match(self, line_id: str, *, expected_receipt: str | None = None) -> None:
        self._approve_receipts([line_id], expected_receipt=expected_receipt)

    def approve_matches(
        self, line_ids: list[str], *, displayed_receipts: Mapping[str, str | None] | None = None,
    ) -> int:
        """Approve selected links or suggestions; a displayed value of None means marked missing."""
        return self._approve_receipts(line_ids, displayed_receipts=displayed_receipts)

    def _approve_receipts(
        self, line_ids: list[str] | None, *, displayed_receipts: Mapping[str, str | None] | None = None,
        expected_receipt: str | None = None,
    ) -> int:
        """Approve selected matches, or only high-confidence ones when no selection is supplied."""
        with self._state_lock:
            lines = self._matching_lines()
            options = self.get_portal_expense_types()
            matches, approved, _ = self._resolved_receipt_links(lines, options)
            if line_ids is None:
                matches = {lid: row for lid, row in matches.items()
                           if not is_paired_payment(row) and _float_safe(row.get("confidence")) >= 0.85}
            if line_ids is None or displayed_receipts is not None:
                scans = load_analyses_snapshot(self.app_dir)
            library: dict[str, dict[str, Any] | None] | None = None
            by_id = {str(line.get("line_id") or "").strip(): line for line in lines}
            if displayed_receipts is not None:
                state = self._read_receipt_library()
                rejected = state.get("rejected_receipts") or {}
            updates = {}
            missing_count = 0
            selected = matches.keys() if line_ids is None else line_ids
            for line_id in selected:
                lid = str(line_id).strip()
                if not lid or (displayed_receipts is not None and lid not in displayed_receipts):
                    continue
                shown = displayed_receipts[lid] if displayed_receipts is not None else None
                match = matches.get(lid, {})
                if _receipt_missing_marked(match.get("reason")):
                    if (line_ids is not None and lid in by_id and shown is None and expected_receipt is None
                            and approved.get(lid, {}).get("receipt_missing") is not True):
                        approved[lid] = {"approved": True, "receipt_missing": True}
                        missing_count += 1
                    continue
                best = str(match.get("best_receipt") or "").strip()
                if expected_receipt is not None and best != expected_receipt:
                    continue
                if displayed_receipts is not None:
                    if not shown or (best and shown != best):
                        continue
                    if not best:
                        line = by_id.get(lid)
                        paths = match.get("review_receipts")
                        if (not line or lid in approved
                                or match.get("reason") == "Rejected by user."
                                or not isinstance(paths, list) or shown not in paths or not _receipt_file_exists(shown)):
                            continue
                        if library is None:
                            library = self._receipt_library(
                                inactive_receipt_filter(self.app_dir), state=state, analyses=scans, for_work=True,
                            )
                        receipt = library.get(shown)
                        if not receipt or _pair_identity(line, receipt) in rejected.get(lid, ()):
                            continue
                        manual = line.get("manual_kind")
                        if manual and has_card_payment_evidence(receipt):
                            continue
                        if manual == "mileage" and not mileage_evidence_agrees(line, receipt):
                            continue
                        if (match.get("possible_split") or receipt.get("equal_payment_hint")
                                or receipt.get("card_charge_conflict") or receipt.get("transaction_canceled")
                                or shows_cancellation("", receipt.get("purchase_facts"))):
                            continue
                        payment = ""
                        if separate_card_payments(receipt):
                            payment = receipt_match_evidence(line, receipt).receipt_payment
                            if not payment:
                                continue
                        details = _suggestion_details(match, options)
                        if details.pop("source_file", None) != shown:
                            details = {}
                        scores = match.get("suggestion_scores")
                        score = scores.get(shown) if isinstance(scores, dict) else None
                        best = shown
                        match = {
                            "best_receipt": shown,
                            "confidence": score / 100 if type(score) is int and 0 <= score <= 100 else 0.99 if manual else 0.0,
                            "reason": "Approved from the displayed receipt suggestion.",
                            "user_selected": True,
                            **details,
                            **({"receipt_payment": payment} if payment else {}),
                        }
                if not _receipt_file_exists(best) or approval_matches_receipt(match, approved.get(lid, {})):
                    continue
                if line_ids is None or displayed_receipts is not None:
                    reserved = receipt_reservations(
                        scans, approved, matches, excluding=lid, include_low_confidence=displayed_receipts is not None,
                    )
                    if payment_is_reserved(reserved, best, payment_reference(match).get("receipt_payment", "")):
                        continue
                approved[lid] = {"source_file": best, "approved": True, **payment_reference(match)}
                updates[lid] = match
            if updates:
                saved = load_receipt_line_matches(self.app_dir)
                saved.update(updates)
                save_receipt_line_matches(self.app_dir, saved)
            if updates or missing_count:
                save_approved_matches(self.app_dir, approved)
            return len(updates) + missing_count

    def unapprove_matches(self, line_ids: list[str]) -> int:
        with self._state_lock:
            approved = load_approved_matches(self.app_dir)
            count = 0
            for line_id in line_ids:
                lid = str(line_id).strip()
                if lid in approved:
                    approved.pop(lid, None)
                    count += 1
            if count:
                save_approved_matches(self.app_dir, approved)
            return count

    def reject_matches(self, line_ids: list[str]) -> int:
        count = 0
        for line_id in line_ids:
            lid = str(line_id).strip()
            if not lid:
                continue
            self.reject_match(lid)
            count += 1
        return count

    def reject_match(self, line_id: str) -> None:
        with self._state_lock:
            matches = load_receipt_line_matches(self.app_dir)
            if line_id in matches:
                lines, _ = load_expense_lines_cache(self.app_dir)
                resolved, _, _ = self._resolved_receipt_links(lines, self.get_portal_expense_types())
                path = resolved.get(line_id, {}).get("best_receipt")
                line = self._transaction_line(lines, line_id)
                scan = next((row for row in load_analyses_snapshot(self.app_dir)
                             if row.get("source_file") == path), None)
                if path and line and scan:
                    state = load_receipt_state(self.app_dir)
                    entries = state.setdefault("rejected_receipts", {}).setdefault(line_id, [])
                    key = _pair_identity(line, scan)
                    if key not in entries:
                        entries.append(key)
                        atomic_write_json(self.app_dir / "state.json", state)
                matches[line_id] = {
                    "best_receipt": None,
                    "confidence": 0.0,
                    "reason": "Rejected by user.",
                }
                save_receipt_line_matches(self.app_dir, matches)
            approved = load_approved_matches(self.app_dir)
            approved.pop(line_id, None)
            save_approved_matches(self.app_dir, approved)

    def reconsider_receipts(self, line_id: str) -> None:
        """Allow matching to reconsider previous rejections without accepting any document."""
        with self._state_lock:
            state = load_receipt_state(self.app_dir)
            state.get("rejected_receipts", {}).pop(line_id, None)
            atomic_write_json(self.app_dir / "state.json", state)
            matches = load_receipt_line_matches(self.app_dir)
            if matches.get(line_id, {}).get("reason") == "Rejected by user.":
                del matches[line_id]
                save_receipt_line_matches(self.app_dir, matches)

    def _purchase_history(self, *, rebuild=False) -> PurchaseHistory:
        def inputs():
            reports = self.history.list()
            inactive = inactive_receipt_filter(self.app_dir, reports)
            active = self._receipt_library(inactive, for_work=True)
            analyses = [scan for path, scan in active.items() if scan and _receipt_file_exists(path)]
            lines, _ = load_expense_lines_cache(self.app_dir)
            return (analyses, lines, load_receipt_line_matches(self.app_dir, inactive_receipt=inactive),
                    load_approved_matches(self.app_dir), reports)

        options = self.get_portal_expense_types()
        return self.vendor_memory.load(options, inputs, rebuild=rebuild)

    def _managed_history(self, *, rebuild=False):
        history = self._purchase_history(rebuild=rebuild)
        history.include_legacy(load_vendor_expense_types_flat(self.app_dir))
        return history

    def vendor_summary(self, *, rebuild=False):
        return self._managed_history(rebuild=rebuild).summary()

    def edit_vendor_memory(self, vendor, *, default=None, forget=False, purchase_id="", category=""):
        with self._state_lock:
            options = self.get_portal_expense_types()
            if (default and default not in options) or (purchase_id and category not in options):
                raise ValueError("Choose an available Oracle expense type.")
            self.vendor_memory.edit(self._managed_history(), vendor, default=default, forget=forget,
                                    purchase_id=purchase_id, category=category)

    def mark_receipt_missing(self, line_id: str) -> None:
        """Flag a transaction as 'receipt missing' so it can proceed without a receipt file."""
        with self._state_lock:
            matches = load_receipt_line_matches(self.app_dir)
            previous = matches.get(line_id, {})
            if _receipt_missing_marked(previous.get("reason")):
                return
            lines, _ = load_expense_lines_cache(self.app_dir)
            line = next((row for row in lines if row.get("line_id") == line_id), {})
            options = self.get_portal_expense_types()
            # Never carry a discarded file's suggestion over to an unrelated charge.
            discarded = previous.get("best_receipt") or previous.get("review_receipts") or (
                previous.get("reason") == "Rejected by user."
            )
            history = self._purchase_history()
            entry = {
                "best_receipt": None, "confidence": 0.0, "reason": _USER_MARKED_RECEIPT_MISSING,
                **({"discarded_receipt": True} if discarded else {}),
                **({"category_edited": True} if previous.get("category_edited") else {}),
            }
            if not discarded:
                for key in ("suggested_expense_type", "category_reason", "from_history", "inferred_description"):
                    if key in previous:
                        entry[key] = previous[key]
            entry = _history_details(history, line, entry, options)
            category = _transaction_type(line, entry, options, history.legacy(load_vendor_expense_types_flat(self.app_dir)))
            entry.pop("mixed_vendor", None)
            matches[line_id] = {**entry, **({"suggested_expense_type": category} if category else {})}
            save_receipt_line_matches(self.app_dir, matches)
            approved = load_approved_matches(self.app_dir)
            if line_id in approved:
                approved.pop(line_id, None)
                save_approved_matches(self.app_dir, approved)

    def unmark_receipt_missing(self, line_id: str) -> None:
        """Remove the missing flag and its approval so the item requires a receipt again."""
        with self._state_lock:
            matches = load_receipt_line_matches(self.app_dir)
            entry = matches.get(line_id, {})
            if _receipt_missing_marked(entry.get("reason")):
                approved = load_approved_matches(self.app_dir)
                if approved.get(line_id, {}).get("receipt_missing") is True:
                    approved.pop(line_id)
                    save_approved_matches(self.app_dir, approved)
                matches.pop(line_id, None)
                save_receipt_line_matches(self.app_dir, matches)

    def set_line_expense_type(self, line_id: str, category: str) -> None:
        """Correct a category without changing the receipt decision or approving a line."""
        with self._state_lock:
            if category not in self.get_portal_expense_types() or line_id not in self._get_valid_line_ids():
                raise ValueError("This transaction or expense type is no longer available.")
            matches = load_receipt_line_matches(self.app_dir)
            row = matches.setdefault(line_id, {})
            row["suggested_expense_type"] = category
            row["category_edited"] = True
            for key in ("inferred_description", "from_history", "category_reason"):
                row.pop(key, None)
            lines, _ = load_expense_lines_cache(self.app_dir)
            line = next((l for l in lines if l.get("line_id") == line_id), {})
            self.vendor_memory.record(line, category)
            save_receipt_line_matches(self.app_dir, matches)

    def update_transaction_details(
        self, line_id: str, *, expense_type: str | None = None, description: str | None = None,
    ) -> None:
        """Save manual details on the transaction, independently of its receipt."""
        with self._state_lock:
            if expense_type is not None and expense_type not in self.get_portal_expense_types():
                raise ValueError("Choose an expense type from the configured Oracle options.")
            if description is not None:
                description = description.strip()
                if description and not valid_rich_description(description):
                    raise ValueError(
                        f"Enter a single-line description of at most {MAX_DESCRIPTION_LENGTH} characters."
                    )
            if line_id.startswith(MANUAL_MATCH_PREFIX):
                if expense_type is not None or description is None:
                    raise ValueError("Edit other cash or mileage details on the draft's own page.")
                self.manual_expenses.update_description(line_id, description)
                return
            lines, meta = load_expense_lines_cache(self.app_dir)
            for line in lines:
                if str(line.get("line_id") or "").strip() != line_id:
                    continue
                if expense_type is not None:
                    line["expense_type_override"] = expense_type
                if description is not None:
                    line["description_override"] = description
                save_expense_lines_cache(
                    self.app_dir, lines, source=meta.get("source") or "step2_credit_card",
                    oracle_scope=meta.get("oracle_scope"),
                )
                if expense_type is not None:
                    self.vendor_memory.record(line, expense_type)
                return
            raise ValueError("This transaction is no longer available.")

    def generate_match_description(
        self, line_id: str, receipt_path: str, ai: ReceiptAIConfig, *,
        cancel_check: Callable[[], bool], on_warning: Callable[[str], None],
    ) -> str:
        """Return an editable draft for just the displayed link. Save details owns persistence."""
        def current_link() -> tuple[dict[str, Any], dict[str, Any]]:
            with self._state_lock:
                lines, _ = load_expense_lines_cache(self.app_dir)
                line = self._transaction_line(lines, line_id)
                inactive = inactive_receipt_filter(self.app_dir)
                matches, _, _ = self._resolved_receipt_links(lines, self.get_portal_expense_types(), inactive=inactive)
                library = self._receipt_library(inactive, for_work=True)
                if (not line or matches.get(line_id, {}).get("best_receipt") != receipt_path
                        or receipt_path not in library or not _receipt_file_exists(receipt_path)):
                    raise ValueError("The linked receipt changed or is unavailable. Check the selected transaction.")
                return line, library[receipt_path] or {"source_file": receipt_path}

        line, receipt = current_link()
        details = suggest_receipt_details(
            line, receipt, [], ai, self.app_dir,
            cancel_check=cancel_check, on_warning=on_warning, description_draft=True,
        )
        description = valid_rich_description(details.get("rich_description"))
        if not description:
            raise ValueError("No description could be generated. Check the receipt details or enter one manually.")
        if current_link() != (line, receipt):
            raise ValueError("The transaction or receipt changed. Generate the description again.")
        return description

    def set_manual_match(self, line_id: str, receipt_path: str, *, allow_shared: bool = False) -> None:
        with self._state_lock:
            inactive = inactive_receipt_filter(self.app_dir)
            if inactive(receipt_path):
                raise ValueError("This receipt is archived. Re-add it in Documents before matching it.")
            library = self._receipt_library(inactive, for_work=True)
            if receipt_path not in library:
                raise ValueError("This receipt was submitted or is no longer in Documents. Re-add it before matching it.")
            if not _receipt_file_exists(receipt_path):
                raise ValueError("The original receipt file is unavailable.")
            matches = load_receipt_line_matches(self.app_dir, inactive_receipt=inactive)
            approved = load_approved_matches(self.app_dir)
            receipt = library[receipt_path] or {}
            reference = {}
            analyses = [row for row in library.values() if row is not None]
            # Include links already displayed by Matching even when the leading
            # suggestion hasn't been materialized in the saved matches yet.
            lines, _ = load_expense_lines_cache(self.app_dir)
            resolved, active_approvals, _ = self._resolved_receipt_links(
                lines, self.get_portal_expense_types(), inactive=inactive,
            )
            line = self._transaction_line(lines, line_id)
            if line is None and line_id.startswith(MANUAL_MATCH_PREFIX):
                raise ValueError("This draft changed or no longer exists. Reload the page.")
            reservations = receipt_reservations(
                analyses, active_approvals, resolved, excluding=line_id, include_low_confidence=True,
            )
            paired = verified_pair_keys(receipt)
            if paired or separate_card_payments(receipt):
                if line and line.get("manual_kind"):
                    raise ValueError("This receipt documents separate card payments. Choose another receipt for this draft.")
                line = line or {}
                payment = receipt_match_evidence(line, receipt).receipt_payment
                if not payment:
                    payment = available_equal_payment(line, receipt, reservations, receipt_path)
                if paired and payment and reservations.get(receipt_path) and not allow_shared:
                    current = resolved.get(line_id, {})
                    if current.get("best_receipt") != receipt_path or current.get("receipt_payment") != payment:
                        raise ReceiptAlreadyLinked("One of the two card payments is already linked.")
                if payment_is_reserved(reservations, receipt_path, payment):
                    raise ValueError("That card payment is already linked to another transaction.")
                if payment:
                    reference = {"receipt_payment": payment}
            elif not allow_shared and payment_is_reserved(reservations, receipt_path, ""):
                other = next((row for row in lines if row.get("line_id") != line_id
                              and resolved.get(row.get("line_id"), {}).get("best_receipt") == receipt_path), {})
                summary = " · ".join(str(other[k]) for k in ("merchant_name", "amount", "currency", "transaction_date")
                                    if other.get(k))
                raise ReceiptAlreadyLinked(f"This receipt is already linked to {summary or 'another transaction'}.")
            details = _suggestion_details(matches.get(line_id, {}), self.get_portal_expense_types())
            if details.pop("source_file", None) != receipt_path:
                details = {}
            matches[line_id] = {
                "best_receipt": receipt_path,
                "confidence": 0.99,
                "reason": "Manually matched by user.",
                **details,
                **reference,
            }
            save_receipt_line_matches(self.app_dir, matches)
            approved[line_id] = {"source_file": receipt_path, "approved": True, **reference}
            save_approved_matches(self.app_dir, approved)

    def approve_all_high_confidence(self) -> int:
        return self._approve_receipts(None)

    # ------------------------------------------------------------------
    # Expense report groups
    # ------------------------------------------------------------------

    def get_expense_report_groups(self) -> list[ExpenseReportGroup]:
        raw = load_expense_report_groups(self.app_dir)
        groups: list[ExpenseReportGroup] = []
        for rid, data in raw.items():
            line_ids = data.get("line_ids", [])
            if not isinstance(line_ids, list):
                line_ids = []
            groups.append(ExpenseReportGroup(
                id=rid,
                name=str(data.get("name", "")).strip() or "Untitled",
                created_at=str(data.get("created_at", "")).strip(),
                line_ids=[str(x) for x in line_ids],
            ))
        groups.sort(key=lambda g: g.created_at or "")
        return groups

    def create_expense_report_group(self, name: str) -> ExpenseReportGroup:
        raw = load_expense_report_groups(self.app_dir)
        rid = str(_uuid.uuid4())
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        raw[rid] = {
            "id": rid,
            "name": name.strip(),
            "created_at": now,
            "line_ids": [],
        }
        save_expense_report_groups(self.app_dir, raw)
        return ExpenseReportGroup(id=rid, name=name.strip(), created_at=now, line_ids=[])

    def rename_expense_report_group(self, report_id: str, name: str) -> None:
        raw = load_expense_report_groups(self.app_dir)
        if report_id in raw:
            raw[report_id]["name"] = name.strip()
            save_expense_report_groups(self.app_dir, raw)

    def delete_expense_report_group(self, report_id: str) -> None:
        raw = load_expense_report_groups(self.app_dir)
        raw.pop(report_id, None)
        save_expense_report_groups(self.app_dir, raw)

    def assign_transactions_to_report(
        self, line_ids: list[str], report_id: str | None
    ) -> None:
        """Move line_ids into report_id. Pass None to move back to Ungrouped."""
        raw = load_expense_report_groups(self.app_dir)
        ids_set = set(line_ids)

        # Remove these line_ids from ALL existing groups first
        for rid, data in raw.items():
            existing = data.get("line_ids", [])
            if not isinstance(existing, list):
                existing = []
            data["line_ids"] = [x for x in existing if str(x) not in ids_set]

        # Add to target group (unless ungrouped)
        if report_id and report_id in raw:
            current = raw[report_id].get("line_ids", [])
            if not isinstance(current, list):
                current = []
            existing_set = set(current)
            for lid in line_ids:
                if lid not in existing_set:
                    current.append(lid)
            raw[report_id]["line_ids"] = current

        save_expense_report_groups(self.app_dir, raw)

    def delete_transactions(self, line_ids: list[str]) -> int:
        """Delete transactions by line_id. Also removes from matches, approvals, and report groups."""
        ids = set(line_ids)
        if not ids:
            return 0
        removed, _ = remove_expense_lines_by_ids(self.app_dir, ids)
        # Also remove from report groups
        raw = load_expense_report_groups(self.app_dir)
        changed = False
        for rid, data in raw.items():
            existing = data.get("line_ids", [])
            if not isinstance(existing, list):
                existing = []
            filtered = [x for x in existing if str(x) not in ids]
            if len(filtered) != len(existing):
                data["line_ids"] = filtered
                changed = True
        if changed:
            save_expense_report_groups(self.app_dir, raw)
        return removed

    def get_grouped_line_ids(self) -> dict[str, str]:
        """Return {line_id: report_id} for all assigned transactions."""
        raw = load_expense_report_groups(self.app_dir)
        mapping: dict[str, str] = {}
        for rid, data in raw.items():
            for lid in data.get("line_ids", []):
                mapping[str(lid)] = rid
        return mapping

    def _submission_scope(self, report_id: str, lines: list[dict[str, Any]]) -> tuple[str, set[str]] | None:
        if report_id not in ("", UNCATEGORIZED_REPORT_ID):
            group = load_expense_report_groups(self.app_dir).get(report_id)
            if not group:
                return None
            name = str(group.get("name", "")).strip() or "Expense Report"
            return name, {str(lid).strip() for lid in group.get("line_ids", []) if str(lid).strip()}

        ids = {lid for line in lines if (lid := str(line.get("line_id") or "").strip())}
        if report_id == UNCATEGORIZED_REPORT_ID:
            ids.difference_update(lid.strip() for lid in self.get_grouped_line_ids())
        return "Expense Report", ids

    def list_submission_manual_drafts(self, report_id: str) -> list[ManualExpense]:
        active = load_expense_report_groups(self.app_dir)
        drafts = [
            row for row in self.manual_expenses.list()
            if not report_id
            or (report_id == UNCATEGORIZED_REPORT_ID and row.report_id not in active)
            or (report_id in active and row.report_id == report_id)
        ]
        if not drafts:
            return []
        submitted_ids = self.submitted_manual_ids()
        return [row for row in drafts if row.id not in submitted_ids]

    def submitted_manual_ids(self) -> set[str]:
        """Identify exact manual drafts already submitted or recorded in History."""
        submitted_ids = {
            entry["id"] for snapshot in self.history.list() for entry in snapshot.get("expenses", [])
            if entry.get("kind") in ("cash", "mileage")
        }
        state = self._load_submission_state() or {}
        result = state.get("result") or {}
        if state.get("completed") and result.get("submitted") is True:
            submitted_ids.update(result.get("manual_expenses", {}).get("entered", []))
        return submitted_ids

    def get_report_readiness(self, report_id: str) -> ReportReadiness:
        """Preview the same card lines that submission will prepare, without approving them."""
        return self._report_plan(report_id)[0]

    def _report_plan(self, report_id: str) -> tuple[ReportReadiness, dict[str, dict]]:
        lines, _ = load_expense_lines_cache(self.app_dir)
        scope = self._submission_scope(report_id, lines)
        if scope is None:
            return ReportReadiness(), {}
        _, ids = scope
        report = ReportReadiness(total_lines=len(ids))
        if report_id not in ("", UNCATEGORIZED_REPORT_ID):
            report.submission_status = get_report_submission_status(self.app_dir, report_id)
        if not ids:
            return report, {}
        by_id = {str(line.get("line_id") or "").strip(): line for line in lines}
        options = self.get_portal_expense_types()
        history = self._purchase_history()
        memory = history.legacy(load_vendor_expense_types_flat(self.app_dir))
        matches, approved, issues = self._resolved_receipt_links(lines, options)
        staged = {}
        for lid in sorted(ids):
            line = by_id.get(lid, {})
            match = matches.get(lid, {})
            best = str(match.get("best_receipt") or "").strip()
            missing = _receipt_missing_marked(match.get("reason"))
            match = _history_details(history, line, match, options)
            category = _transaction_type(line, match, options, memory)
            issue = ""
            if missing:
                report.receipt_missing_marked += 1
                report.approved += 1
            elif _receipt_file_exists(best):
                report.with_receipt += 1
                confirmed = approval_matches_receipt(match, approved.get(lid, {}))
                report.approved += confirmed
                if is_paired_payment(match) and not confirmed:
                    report.matched += 1
                    report.needs_fix_line_ids.append(lid)
                    report.pending_payment_line_ids.append(lid)
                    issue = "Approve this separate payment in Matching after checking both charges."
            else:
                report.needs_fix_line_ids.append(lid)
                if best:
                    issue = "Receipt file missing from disk"
                elif lid in issues:
                    issue = issues[lid]
                else:
                    report.no_receipt_line_ids.append(lid)
                    issue = "No receipt matched"

            if category:
                report.classified += 1
            if not issue:
                report.matched += 1
                if category:
                    staged[lid] = {**match, "suggested_expense_type": category}
                else:
                    report.missing_justification_line_ids.append(lid)
                    issue = "Choose an expense type in Matching." if options else "Add your Oracle expense types in Settings."
            if issue:
                report.attention_items.append(AttentionItem(
                    line_id=lid, merchant=str(line.get("merchant_name") or ""),
                    date=str(line.get("transaction_date") or ""), amount=str(line.get("amount") or ""),
                    currency=str(line.get("currency") or "USD"), issue=issue,
                ))
        report.needs_fix = len(report.needs_fix_line_ids)
        report.missing_justification = len(report.missing_justification_line_ids)
        report.submittable_lines = len(staged)
        report.ready = len(staged) == len(ids)
        report.submittable = bool(staged) and not report.missing_justification
        return report, staged

    def delete_report_completely(self, report_id: str) -> dict[str, Any]:
        """Delete a report, its transactions, and associated receipt documents.

        Merchant classifications (vendor_expense_types.json) are preserved.
        """
        return delete_report_with_data(self.app_dir, report_id)

    def excluded_report_line_count(self, report_id: str) -> int:
        report = load_expense_report_groups(self.app_dir).get(report_id, {})
        return len(set(report.get("line_ids", [])) & set(report.get("excluded_card_line_ids", [])))

    def mark_report_submitted(self, report_id: str, *, keep_documents: bool = False) -> dict[str, Any]:
        """Preserve a read-only snapshot before hiding the active report."""
        with self._state_lock:
            report = load_expense_report_groups(self.app_dir).get(report_id)
            if not report:
                return {"error": "Report not found", "report_id": report_id}
            excluded = set(report.get("excluded_card_line_ids", [])) & set(report.get("line_ids", []))
            if excluded:
                included = [lid for lid in report["line_ids"] if lid not in excluded]
                if not included:
                    state = self._submission_state_for_report(report_id) or {}
                    entered = state.get("result", {}).get("manual_expenses", {}).get("entered", [])
                    if not state.get("completed") or not entered or not any(
                        row.id in entered and row.report_id == report_id for row in self.manual_expenses.list()
                    ):
                        return {"error": "No charges from this Oracle draft remain in the report.", "report_id": report_id}
                # The skipped charges may share receipts with the prepared ones.
                keep_documents = True
                report = {**report, "line_ids": included}
            lines, _ = load_expense_lines_cache(self.app_dir)
            inactive = inactive_receipt_filter(self.app_dir)
            matches, approved = self._active_receipt_links(inactive)
            submission_id = self._archive_report(
                report_id, report, lines, matches, approved,
                keep_documents=keep_documents, inactive=inactive,
            )
            result = soft_delete_report(
                self.app_dir, report_id, countdown_days=5, keep_documents=keep_documents,
                inactive_receipt=inactive, history_id=submission_id, excluded_line_ids=excluded,
            )
            result["history_id"] = submission_id
            return result

    def _archive_report(
        self, report_id: str, report: dict[str, Any],
        lines: list[dict[str, Any]], matches: dict[str, Any],
        approved: dict[str, Any], *, recovered: bool = False, keep_documents: bool = False,
        inactive: Callable[[str], bool] | None = None,
    ) -> str:
        line_ids = {str(lid) for lid in report.get("line_ids", [])}
        legacy_types = load_vendor_expense_types_flat(self.app_dir) if recovered else {}
        settings = self._load_settings_raw()
        options = _clean_expense_type_options(settings.get("portal_expense_types"))
        state = self._load_submission_state()
        submission_result = (
            state.get("result", {}) if state and state.get("report_id") == report_id
            and state.get("completed") else {}
        )
        applied_details = submission_result.get("card_expense_details", {})
        receipt_lines: dict[str, list[str]] = {}
        expenses = []
        for line in lines:
            lid = str(line.get("line_id", "")).strip()
            if lid not in line_ids:
                continue
            match = matches.get(lid, {})
            approval = approved.get(lid, {})
            sources = list(dict.fromkeys(
                str(source).strip() for source in (
                    approval.get("source_file"), match.get("best_receipt"),
                ) if source and str(source).strip()
            ))
            for source in sources:
                receipt_lines.setdefault(source, []).append(lid)
            merchant = str(line.get("merchant_name", "")).strip()
            accepted = _approved_receipt_match(match, approval)
            expense_type = _expense_type_override(line, options) or _line_expense_type(accepted, options)
            description = _transaction_description(line, accepted)
            details = applied_details.get(lid, {})
            if recovered:
                merchant_key = re.sub(r"\s+", " ", merchant).lower()
                expense_type = legacy_types.get(merchant_key, "") or line.get("cached_expense_type", "")
            expenses.append({
                "id": lid, "kind": "credit_card", "merchant": merchant,
                "date": str(line.get("transaction_date", "")),
                "amount": str(line.get("amount", "")),
                "currency": str(line.get("currency") or "USD"),
                "expense_type": details.get("expense_type", expense_type),
                "description": details.get("description", description or str(
                    line.get("description") or line.get("justification") or (expense_type if not recovered else "")
                )),
                "receipt_sources": sources, "raw_line": line,
                "match": match, "approval": approval,
            })
        # For partial drafts only archive documents tied to included charges.
        if not report.get("excluded_card_line_ids"):
            for source, assigned_report in self.get_receipt_report_assignments().items():
                if assigned_report == report_id:
                    receipt_lines.setdefault(source, [])
        for source in report.get("receipt_files", []):
            receipt_lines.setdefault(source, [])
        for source, record in load_submitted_receipts(self.app_dir).items():
            lid = str(record.get("line_id", ""))
            if lid in line_ids:
                receipt_lines.setdefault(source, [])
                if lid not in receipt_lines[source]:
                    receipt_lines[source].append(lid)
        analyses = {
            str(a.get("source_file", "")): a for a in load_analyses_snapshot(self.app_dir)
        }
        receipts = [
            {"source_file": source, "line_ids": ids, "analysis": analyses.get(source, {})}
            for source, ids in receipt_lines.items() if inactive is None or not inactive(source)
        ]
        manual_result = submission_result.get("manual_expenses", {})
        entered = set(manual_result.get("entered", []))
        if entered:
            from dataclasses import asdict

            for entry in self.manual_expenses.list():
                if entry.report_id == report_id and entry.id in entered:
                    expense = asdict(entry)
                    expense["oracle_amount"] = manual_result.get("oracle_amounts", {}).get(entry.id, "")
                    expense["receipt_sources"] = []
                    expenses.append(expense)
        return self.history.create({
            "report_id": report_id,
            "report_name": report.get("name") or report.get("report_name") or "Untitled",
            "submitted_at": report.get("marked_at") or datetime.now(timezone.utc).isoformat(),
            "created_at": report.get("created_at", ""),
            "recovered": recovered,
            "keep_documents": keep_documents,
            "expenses": expenses, "receipts": receipts,
            "submission_result": submission_result,
        }, allow_missing=recovered)

    def preserve_pending_history(self) -> None:
        """Recover pre-History reports before the old cleanup can destroy them."""
        with self._state_lock:
            pending = load_pending_deletions(self.app_dir)
            for report_id, entry in pending.items():
                if entry.get("history_id"):
                    continue
                entry["history_id"] = self._archive_report(
                    report_id, entry, entry.get("cached_lines", []),
                    entry.get("cached_matches", {}), entry.get("cached_approved", {}),
                    recovered=True, keep_documents=bool(entry.get("keep_documents")),
                )
                save_pending_deletions(self.app_dir, pending)
            kept = {
                entry["history_id"] for entry in pending.values()
                if entry.get("keep_documents") and "keep_documents" not in self.history.get(entry["history_id"])
            }
            if kept:
                # Older snapshots did not record the user's Keep receipt documents choice.
                state = load_receipt_state(self.app_dir)
                saved = set(_receipt_state_paths(state, KEPT_HISTORY_DOCUMENTS))
                if not kept <= saved:
                    state[KEPT_HISTORY_DOCUMENTS] = sorted(saved | kept)
                    atomic_write_json(self.app_dir / "state.json", state)

    def get_pending_deletions(self) -> list[dict[str, Any]]:
        """Return all reports pending permanent deletion, sorted by deletion date."""
        raw = load_pending_deletions(self.app_dir)
        items = list(raw.values())
        items.sort(key=lambda x: x.get("delete_after", ""))
        return items

    def restore_report(self, report_id: str) -> dict[str, Any]:
        """Restore a soft-deleted report back to active views."""
        with self._state_lock:
            return restore_pending_deletion(self.app_dir, report_id)

    def purge_expired(self) -> list[dict[str, Any]]:
        """Clean up active data without deleting permanent history snapshots."""
        self.preserve_pending_history()
        with self._state_lock:
            inactive = inactive_receipt_filter(self.app_dir)
            history_root = self.history.root.resolve()
            return purge_expired_deletions(
                self.app_dir,
                can_purge_receipt=lambda path: inactive(path)
                and not Path(path).expanduser().resolve().is_relative_to(history_root),
            )

    def prepare_report_for_submission(self, report_id: str) -> dict[str, Any]:
        """Persist the reviewed receipt, payment and type together before building the Oracle payload."""
        with self._state_lock:
            if report_id not in ("", UNCATEGORIZED_REPORT_ID) and report_id not in load_expense_report_groups(self.app_dir):
                return {"error": "Report not found"}
            report, staged = self._report_plan(report_id)
            if not report.total_lines:
                return {"error": "Report has no transactions"}
            if report.missing_justification:
                return {"error": f"{report.missing_justification} transaction(s) still need an expense type."}
            if not staged:
                if report.pending_payment_line_ids:
                    return {"error": "Approve the separate payments in Matching before submitting."}
                return {"error": "Report has no transactions ready to submit"}

            matches = load_receipt_line_matches(self.app_dir)
            approved = load_approved_matches(self.app_dir)
            for lid, match in staged.items():
                if best := match.get("best_receipt"):
                    approved[lid] = {"source_file": best, "approved": True, **payment_reference(match)}
                elif approved.get(lid, {}).get("receipt_missing") is not True:
                    approved.pop(lid, None)
            matches.update(staged)
            save_receipt_line_matches(self.app_dir, matches)
            save_approved_matches(self.app_dir, approved)
            return {
                "approved": report.with_receipt - len(report.pending_payment_line_ids),
                "receipt_missing_marked": report.receipt_missing_marked,
                "skipped_missing_receipt": report.needs_fix - len(report.pending_payment_line_ids),
                **({"skipped_pending_payments": len(report.pending_payment_line_ids)} if report.pending_payment_line_ids else {}),
                "classified": len(staged),
                "ready_total": len(staged), "total": report.total_lines,
            }

    def _recover_printed_match_fields(
        self, lines: list[dict[str, Any]], analyses: list[dict[str, Any]], available: list[dict[str, Any]],
        merchant_aliases: dict[str, str], on_status: Callable[[str], None] | None,
    ) -> list[dict[str, Any]]:
        from local_receipts import recover_printed_match_fields, supports_purchase_date_recovery
        from web.activity_log import activity_log

        log = on_status or (lambda message: activity_log.emit("info", message))
        pending: list[tuple[Path, dict[str, Any], bool, bool]] = []
        for receipt in available:
            source = str(receipt.get("source_file") or "").strip()
            if not source or receipt.get("card_charge_conflict"):
                continue
            path = Path(source)
            if not supports_purchase_date_recovery(path):
                continue
            evidence = [receipt_match_evidence(line, receipt, merchant_aliases) for line in lines]
            merchant = [facts for facts in evidence if facts.merchant_matches]
            date_missing = not (receipt.get("receipt_date") or receipt.get("transaction_date"))
            needs_date = date_missing and not receipt.get("date_edited") and any(facts.exact_amount for facts in merchant)
            needs_total = not (receipt.get("printed_total_verified") or receipt.get("card_payments")) and any(
                facts.amount_delta is not None and not facts.exact_amount and (
                    (facts.date_gap is not None and facts.date_gap <= DEFAULT_DATE_WINDOW_DAYS)
                    or (needs_date and facts.date_gap is None)
                ) for facts in merchant
            )
            # A billing operator and the hotel on the folio can have different names.
            needs_total = needs_total or should_recheck_split(lines, receipt)
            if needs_date or needs_total:
                pending.append((path, receipt, needs_date, needs_total))
        if not pending:
            return analyses

        recovered: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for i, (path, receipt, needs_date, needs_total) in enumerate(pending, start=1):
            if activity_log.is_cancel_requested():
                break
            activity_log.set_progress((i - 1) / len(pending), f"Checking printed receipt details {i}/{len(pending)}")
            try:
                verified = recover_printed_match_fields(path, receipt, needs_date=needs_date, needs_total=needs_total)
            except (ImportError, OSError, RuntimeError, ValueError):
                log(f"REVIEW REQUIRED: Could not verify printed receipt details in {path.name}.")
                continue
            if verified != receipt:
                recovered[str(receipt["source_file"]).strip()] = (receipt, verified)
        activity_log.set_progress(None, "Matching receipts")
        if not recovered:
            return analyses

        with self._state_lock:
            inactive = inactive_receipt_filter(self.app_dir)
            current = load_analyses_snapshot(self.app_dir)
            library = self._receipt_library(inactive, state=load_receipt_state(self.app_dir), analyses=current, for_work=True)
            changed = 0
            for index, receipt in enumerate(current):
                source = str(receipt.get("source_file") or "").strip()
                update = recovered.get(source)
                if update and library.get(source) and _receipt_analysis_with_taken_date(library[source], source) == update[0]:
                    verified = dict(update[1])
                    if "photo_taken_date" not in receipt:
                        verified.pop("photo_taken_date", None)
                    current[index] = verified
                    changed += 1
            if changed:
                save_analyses_snapshot(self.app_dir, current)
        if changed:
            log(f"Recovered printed dates, totals or payments on {changed} previously scanned receipt(s).")
        return self._matching_receipt_inputs(inactive)[0]

    def _prepare_matching_receipts(
        self, lines: list[dict[str, Any]], analyses: list[dict[str, Any]], reservations: dict[str, set[str]],
        merchant_aliases: dict[str, str], ai: ReceiptAIConfig, on_status: Callable[[str], None] | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        from matching.pipeline import representative_receipt_copy
        from receipt_matching import distinct_matching_photos
        from web.activity_log import activity_log

        reserved = {path for path, payments in reservations.items() if "" in payments}
        available = [r for r in analyses if str(r.get("source_file") or "").strip() not in reserved]
        repaired = self._recover_printed_match_fields(lines, analyses, available, merchant_aliases, on_status)
        if repaired is not analyses:
            analyses = repaired
            available = [r for r in analyses if str(r.get("source_file") or "").strip() not in reserved]
        # Prefer a stable original across re-exports. Never combine differing
        # scans or use merchant, date and total alone to identify a copy.
        exports: dict[str, list[dict]] = {}
        for scan in available:
            if key := scan.get("document_text_hash"):
                exports.setdefault(key, []).append(scan)
        excluded = set()
        for copies in exports.values():
            if len(copies) < 2:
                continue
            copies.sort(key=lambda r: r["source_file"])
            chosen = representative_receipt_copy(copies)
            if chosen is not None:
                excluded.update(r["source_file"] for i, r in enumerate(copies) if i != chosen)
        if excluded:
            available = [r for r in available if r.get("source_file") not in excluded]
        reread_keys: dict[str, str] = {}
        distinct = distinct_matching_photos(
            lines, available, merchant_aliases, reserved,
            on_warning=lambda message: activity_log.emit("warning", message),
            cancelled=activity_log.is_cancel_requested,
            include_local_checks=ai.mode == "local",
            partially_reserved=reservations.keys() - reserved, reread_keys=reread_keys,
        )
        if reread_keys:
            distinct = [
                {**row, "_visual_cache_key": key} if (key := reread_keys.get(row["source_file"])) else row
                for row in distinct
            ]
        rejected = load_receipt_state(self.app_dir).get("rejected_receipts") or {}
        if rejected:
            checked = []
            for scan in distinct:
                blocked = {
                    lid for line in lines if (lid := line.get("line_id")) in rejected
                    and _pair_identity(line, scan) in rejected[lid]
                }
                checked.append({**scan, "_rejected_lines": blocked} if blocked else scan)
            distinct = checked
        return analyses, distinct

    def _pending_pair_count(self, lines: list[dict], scans: list[dict]) -> int:
        """Count only links the user can actually review, including after a targeted rescan."""
        if not any(scan.get("verified_pair") for scan in scans):
            return 0
        all_lines, _ = load_expense_lines_cache(self.app_dir)
        matches, approved, _ = self._resolved_receipt_links(all_lines, self.get_portal_expense_types())
        return sum(
            lid not in approved and is_paired_payment(matches.get(lid, {}))
            for line in lines if (lid := line.get("line_id"))
        )

    def run_matching_pipeline(self, on_status=None) -> dict[str, Any]:
        """Run deterministic + LLM matching. Returns summary dict."""
        from matching.pipeline import match_transactions_to_receipts

        log = on_status or (lambda s: None)
        lines, _ = load_expense_lines_cache(self.app_dir)
        history = self.history.list()
        inactive = inactive_receipt_filter(self.app_dir, history)
        analyses, _ = self._matching_receipt_inputs(inactive)
        if not lines:
            return {"error": "No transactions loaded"}
        if not analyses:
            return {"error": "No receipts analyzed"}

        scope = {line["line_id"] for line in lines}
        existing_matches, approved = self._active_receipt_links(inactive, checking=scope)
        booked = _existing_split_matches(analyses, existing_matches)
        protected = _protected_receipt_lines(existing_matches, approved) | booked.keys()
        reservations = receipt_reservations(analyses, approved, booked)
        aliases = approved_merchant_aliases(lines, analyses, approved, history=history)
        ai = self.get_receipt_ai_config()
        targets = [line for line in lines if str(line.get("line_id") or "").strip() not in protected]
        analyses, available = self._prepare_matching_receipts(targets, analyses, reservations, aliases, ai, on_status)
        deterministic = match_transactions_to_receipts(
            targets, available, merchant_aliases=aliases, reservations=reservations,
        )
        assessment_key = _receipt_assessment_key(analyses)

        updated_ids: set[str] = set()
        for row in deterministic:
            tid = str(row.get("transaction_id", "")).strip()
            rid = str(row.get("receipt_id") or "").strip()
            conf = float(row.get("confidence", 0))
            if not tid or tid in protected:
                continue
            if not rid or conf < 0.60:
                _record_receipt_review(existing_matches, tid, row, assessment_key)
                continue
            if tid in existing_matches:
                old_conf = _float_safe(existing_matches[tid].get("confidence"))
                if old_conf >= conf and _receipt_file_exists(existing_matches[tid].get("best_receipt")):
                    continue
            existing_matches[tid] = _automatic_match(rid, conf, str(row["reasoning"]), row)
            updated_ids.add(tid)

        rank_suggestions(targets, available, existing_matches, approved, aliases)
        self._save_matches_with_details(lines, analyses, existing_matches, ai)
        updated = len(updated_ids) + self._pending_pair_count(targets, analyses)
        log(f"Updated {updated} matches")
        return {"updated": updated, "total": len(lines)}

    def _save_matching_results(
        self, matches: dict[str, dict[str, Any]], analyses: list[dict], *, target_ids: set[str],
    ) -> None:
        with self._state_lock:
            # Matching can span several minutes. Recheck the evidence before publishing links.
            inactive = inactive_receipt_filter(self.app_dir)
            previous, approved = self._active_receipt_links(inactive, checking=target_ids)
            current = {r.get("source_file"): _scan_identity(r) for r in load_analyses_snapshot(self.app_dir)}
            original = {r.get("source_file"): _scan_identity(r) for r in analyses}
            rejected = load_receipt_state(self.app_dir).get("rejected_receipts") or {}
            current_lines = (
                self._matching_lines() if any(lid.startswith(MANUAL_MATCH_PREFIX) for lid in matches.keys() | target_ids)
                else load_expense_lines_cache(self.app_dir)[0]
            )
            lines = {str(line.get("line_id") or "").strip(): line for line in current_lines}
            by_path = {r.get("source_file"): r for r in analyses}
            protected = _protected_receipt_lines(previous, approved)
            for lid, row in list(matches.items()):
                if lid not in target_ids:
                    continue
                path = row.get("best_receipt")
                if lid in protected:
                    if lid in previous:
                        matches[lid] = previous[lid]
                elif row.get("review_receipts") and not path:
                    def stale(source: str) -> bool:
                        return bool(source and (
                            current.get(source) != original.get(source)
                            or (lid in rejected and source in by_path
                                and _pair_identity(lines.get(lid, {}), by_path[source]) in rejected[lid])
                        ))
                    _exclude_receipt_paths({lid: row}, stale, reason="")
                elif row.get("auto_matched") and path and (
                    current.get(path) != original.get(path)
                    or (lid in rejected and path in by_path
                        and _pair_identity(lines.get(lid, {}), by_path[path]) in rejected[lid])
                ):
                    if lid in previous:
                        matches[lid] = previous[lid]
                    else:
                        del matches[lid]
            _exclude_archived_matches(matches, inactive)
            for lid in matches.keys() - lines.keys():
                matches.pop(lid)
            # Other reports can change while this job is running. Publish only
            # the requested lines against the latest saved links.
            saved = load_receipt_line_matches(self.app_dir)
            # Retire mismatched approvals before writing a replacement. Even
            # a new result pointing to the old file must start unapproved.
            stored = load_approved_matches(self.app_dir)
            stale_ids = {lid for lid in target_ids & stored.keys() & matches.keys()
                         if lid not in protected and not inactive(str(stored[lid].get("source_file") or ""))
                         and not approval_matches_receipt(saved.get(lid, {}), stored[lid])}
            if stale_ids:
                for lid in stale_ids:
                    stored.pop(lid)
                save_approved_matches(self.app_dir, stored)
            for lid in target_ids:
                if lid in matches:
                    saved[lid] = matches[lid]
                elif lid not in protected:
                    saved.pop(lid, None)
            save_receipt_line_matches(self.app_dir, saved)

    def _save_matches_with_details(
        self, lines: list[dict], analyses: list[dict], matches: dict[str, dict[str, Any]],
        ai: ReceiptAIConfig,
    ) -> None:
        self._save_matching_results(matches, analyses, target_ids={line["line_id"] for line in lines})
        self._suggest_matching_details(lines, analyses, matches, ai)

    def _suggest_matching_details(
        self, lines: list[dict], analyses: list[dict], matches: dict[str, dict[str, Any]],
        ai: ReceiptAIConfig,
    ) -> None:
        from openai import OpenAIError
        from local_qwen import LocalScanCancelled
        from web.activity_log import activity_log

        options = self.get_portal_expense_types()
        history = self._purchase_history()
        memory = history.legacy(load_vendor_expense_types_flat(self.app_dir))
        by_source = {str(receipt.get("source_file") or ""): receipt for receipt in analyses}
        updates: dict[str, tuple[dict, dict[str, Any]]] = {}
        pending = []
        for line in lines:
            match = matches.get(str(line.get("line_id") or "").strip(), {})
            manual = bool(line.get("manual_kind"))
            detail_options = [] if manual else options
            path = str(match.get("best_receipt") or "")
            preview = None
            if manual and not path:
                continue
            if not path and not _receipt_missing_marked(match.get("reason")) and match.get("review_receipts"):
                paths = match.get("review_receipts")
                if not isinstance(paths, list):
                    continue
                path = next((p for p in paths if isinstance(p, str) and p in by_source and _receipt_file_exists(p)), "")
                if not path:
                    continue
                preview = _suggestion_details(match, options)
                if preview.get("source_file") != path:
                    preview = {"source_file": path}
            elif path and not _receipt_file_exists(path):
                continue
            elif not path and (not match or not line.get("merchant_name")):
                continue
            details = preview if preview is not None else match
            needs_type = bool(detail_options) and details.get("suggested_expense_type") not in detail_options
            if not path and options and _can_use_history(line, match):
                if hint := history.suggest(line, options):
                    updates[str(line["line_id"]).strip()] = (match, {**hint, "from_history": True})
                    continue
                if history.mixed(line):
                    continue
            if needs_type and not path and (guess := vendor_expense_type(
                line.get("merchant_name"), options, memory, fallback=ai.mode == "openai" and not ai.api_key,
            )):
                updates[str(line["line_id"]).strip()] = (match, {"suggested_expense_type": guess})
                continue
            needs_description = (
                bool(path) and not isinstance(line.get("description_override"), str)
                and not valid_rich_description(details.get("rich_description"))
            )
            if needs_type or needs_description:
                # Verified items remain useful even if the selected model is unavailable.
                direct = document_details(line, by_source.get(path, {}), detail_options, needs_description, memory)
                if not needs_type:
                    direct.pop("suggested_expense_type", None)
                if direct:
                    if direct.get("suggested_expense_type"):
                        direct["category_reason"] = "Based on the purchased items on this receipt."
                    update = {"suggestion_details": {**preview, **direct}} if preview is not None else direct
                    updates[str(line["line_id"]).strip()] = (match, update)
                    if (not needs_type or "suggested_expense_type" in direct) and (
                        not needs_description or "rich_description" in direct
                    ):
                        continue
                pending.append((line, match, path, preview, needs_description))
        if not pending and not updates:
            return
        if not options and any(not line.get("manual_kind") for line in lines):
            activity_log.emit("warning", "Add your Oracle expense types in Settings to suggest categories.")
        if pending and ai.mode == "openai" and not ai.api_key:
            activity_log.emit("warning", ai.missing_key_message)
            pending.clear()

        resource_failure = ""
        for i, (line, match, path, preview, needs_description) in enumerate(pending, start=1):
            if activity_log.is_cancel_requested():
                break
            details = preview if preview is not None else match
            receipt = by_source.get(path, {"source_file": path}) if path else None
            activity_log.set_progress((i - 1) / len(pending), f"Generating expense details {i}/{len(pending)}")
            lid = str(line["line_id"]).strip()
            detail_options = [] if line.get("manual_kind") else options
            activity_log.mark_item_processing(lid)
            try:
                context = history.context(line, receipt, detail_options) if ai.mode == "local" and not line.get("manual_kind") else []
                suggestion = suggest_receipt_details(
                    line, receipt, detail_options, ai, self.app_dir,
                    provisional=preview is not None, vendor_context=context,
                    cancel_check=activity_log.is_cancel_requested,
                    on_warning=lambda message: activity_log.emit("warning", message),
                )
                if not detail_options or details.get("suggested_expense_type") in detail_options:
                    suggestion.pop("suggested_expense_type", None)
                elif "suggested_expense_type" not in suggestion:
                    activity_log.emit("warning", "The model could not identify an expense type from the available details.")
                if suggestion.get("suggested_expense_type"):
                    suggestion["category_reason"] = (
                        "Qwen considered this charge and prior purchases from this vendor. Review the suggestion."
                        if context else "Suggested by the selected model from the available purchase details."
                    )
                if not needs_description:
                    suggestion.pop("rich_description", None)
                if suggestion:
                    if lid in updates:
                        previous = updates[lid][1]
                        suggestion = {**previous.get("suggestion_details", previous), **suggestion}
                    update = {"suggestion_details": {**preview, **suggestion}} if preview is not None else suggestion
                    updates[lid] = (match, update)
            except LocalScanCancelled:
                break
            except OpenAIError:
                activity_log.emit("warning", "OpenAI could not suggest expense details; review the match manually.")
            except (OSError, ValueError, RuntimeError, MemoryError) as exc:
                if ai.mode == "local" and (resource_failure := local_resource_message(exc)):
                    break
                if isinstance(exc, MemoryError):
                    raise
                activity_log.emit("warning", f"Could not suggest expense details: {exc}")
            finally:
                activity_log.mark_item_done(lid)
        if updates:
            with self._state_lock:
                current = load_receipt_line_matches(self.app_dir)
                changed = False
                for lid, (previous, suggestion) in updates.items():
                    if current.get(lid) == previous:
                        current[lid].update(suggestion)
                        changed = True
                if changed:
                    save_receipt_line_matches(self.app_dir, current)
        if resource_failure:
            raise LocalResourceError(
                f"Matches were saved, but Qwen stopped suggesting expense details. {resource_failure} "
                "Review missing categories and descriptions before submitting."
            )

    def _classify_without_receipts(self, lines: list[dict], matches: dict, ai: ReceiptAIConfig) -> bool:
        """Categorize unlinked charges without replacing existing receipt decisions."""
        candidates = [
            line for line in lines if not line.get("manual_kind") and line.get("merchant_name") and line.get("line_id")
            and not matches.get(line["line_id"], {}).get("best_receipt")
        ]
        if not candidates or not self.get_portal_expense_types():
            return False
        for line in candidates:
            matches.setdefault(line["line_id"], {"decision": "no_match", "reason": "No receipts scanned."})
        self._save_matches_with_details(candidates, [], matches, ai)
        return True

    def suggest_expense_details_for_lines(self, line_ids: list[str], *, ai: ReceiptAIConfig) -> dict[str, Any]:
        """Fill expense details without retrying receipt matching."""
        inactive = inactive_receipt_filter(self.app_dir)
        matches, approved = self._active_receipt_links(inactive)
        target_ids = set(line_ids) & _protected_receipt_lines(matches, approved)
        lines, _ = load_expense_lines_cache(self.app_dir)
        targets = [line for line in lines if line["line_id"] in target_ids]
        if not targets:
            return {"total": 0, "notice": "No eligible transactions need expense details."}
        analyses, _ = self._matching_receipt_inputs(inactive)
        self._suggest_matching_details(targets, analyses, matches, ai)
        return {"total": len(targets)}

    def run_full_matching_pipeline(
        self, on_status=None, *, ai: ReceiptAIConfig | None = None,
        report_id: str = "", line_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Match by rule, then by model. Explicit IDs limit work to still-unmatched lines."""
        from local_qwen import LocalScanCancelled
        from web.activity_log import activity_log
        from matching.pipeline import match_transactions_to_receipts

        all_lines = self._matching_lines()
        lines = all_lines
        if report_id:
            owners = self.get_grouped_line_ids()
            report_ids = {group.id for group in self.get_expense_report_groups()}
            owners.update({
                line["line_id"]: assigned for line in lines
                if line.get("manual_kind") and (assigned := line["manual_report_id"]) in report_ids
            })
            owner = "" if report_id == "__uncategorized__" else report_id
            lines = [line for line in lines if owners.get(line["line_id"], "") == owner]
        if line_ids is not None:
            requested = set(line_ids)
            lines = [line for line in lines if line["line_id"] in requested]
        if not lines and (report_id or line_ids is not None):
            return {"error": "No matching transactions remain in this view. Refresh Matching and try again."}
        if not lines:
            activity_log.emit("error", "No transactions loaded")
            return {"error": "No transactions loaded"}
        history = self.history.list()
        inactive = inactive_receipt_filter(self.app_dir, history)
        visible_matches: dict[str, dict[str, Any]] = {}
        if line_ids is not None:
            visible_matches, _, _ = self._resolved_receipt_links(
                all_lines, self.get_portal_expense_types(), inactive=inactive,
            )

            def still_unmatched(line_id: str) -> bool:
                match = visible_matches.get(line_id, {})
                return _auto_match_eligible(
                    _receipt_file_exists(str(match.get("best_receipt") or "").strip()), match.get("reason"),
                )

            lines = [line for line in lines if still_unmatched(line["line_id"])]
            if not lines:
                notice = "No unmatched transactions to check."
                activity_log.emit("info", notice)
                return {"deterministic_updated": 0, "llm_updated": 0, "total": 0, "notice": notice}
        analyses, missing_paths = self._matching_receipt_inputs(inactive)
        input_warnings: list[str] = []
        if missing_paths:
            input_warnings.append(_missing_receipt_notice(len(missing_paths)))
        archived_count = _history_receipt_overlap_count([line for line in lines if not line.get("manual_kind")], history)
        if archived_count:
            noun = "charge" if archived_count == 1 else "charges"
            input_warnings.append(
                f"History lists receipt copies for {archived_count} matching imported {noun}. "
                "Check their Oracle status before matching or submitting them again."
            )
        input_notice = _missing_receipt_result(len(missing_paths))
        if input_warnings:
            input_notice["notice"] = " ".join(input_warnings)
        scope = {line["line_id"] for line in lines}
        existing_matches, approved = self._active_receipt_links(inactive, checking=scope)
        for warning in input_warnings:
            if on_status:
                on_status(f"REVIEW REQUIRED: {warning}")
            else:
                activity_log.emit("warning", warning)
        if not analyses:
            classified = self._classify_without_receipts(lines, existing_matches, ai or self.get_receipt_ai_config())
            if any(line.get("manual_kind") for line in lines):
                notice = "No available receipts have been scanned. Manual drafts use their saved details."
                if on_status:
                    on_status(f"REVIEW REQUIRED: {notice}")
                else:
                    activity_log.emit("warning", notice)
                input_notice["notice"] = " ".join(filter(None, (input_notice.get("notice"), notice)))
                classified = True
            if classified:
                return {"deterministic_updated": 0, "llm_updated": 0, "total": len(lines), **input_notice}
            error = "No available receipts have been scanned."
            activity_log.emit("error", error)
            return {"error": error, **input_notice}

        activity_log.emit("step", f"Loaded {len(lines)} transactions, {len(analyses)} receipts")

        ai = ai or self.get_receipt_ai_config()
        booked = _existing_split_matches(analyses, existing_matches) if line_ids is None else {}
        protected = _protected_receipt_lines(existing_matches, approved) | booked.keys()
        # Out-of-scope links still reserve their receipts, even before approval.
        booked.update({lid: m for lid, m in existing_matches.items() if lid not in scope})
        # Some verified payment links are resolved for review, not written to disk.
        retained_proposals = {
            lid: match for lid, match in visible_matches.items()
            if lid not in scope and match.get("best_receipt") and not booked.get(lid, {}).get("best_receipt")
        }
        booked.update(retained_proposals)
        reservations = receipt_reservations(analyses, approved, booked, include_low_confidence=line_ids is not None)
        targets = [line for line in lines if str(line.get("line_id") or "").strip() not in protected]
        aliases = approved_merchant_aliases(all_lines, analyses, approved, history=history)
        with activity_log.processing(*(str(line.get("line_id") or "").strip() for line in targets)):
            analyses, available_analyses = self._prepare_matching_receipts(
                targets, analyses, reservations, aliases, ai, on_status,
            )
            if activity_log.is_cancel_requested():
                return {"cancelled": True}

            activity_log.emit(
                "match", "Phase 1 \u2014 Deterministic matching (amount \u00b7 date \u00b7 merchant)"
            )
            deterministic = match_transactions_to_receipts(
                targets, available_analyses, merchant_aliases=aliases, reservations=reservations,
            )
            assessment_key = _receipt_assessment_key(analyses)

        deterministic_ids: set[str] = set()
        for row in deterministic:
            tid = str(row.get("transaction_id", "")).strip()
            rid = str(row.get("receipt_id") or "").strip()
            try:
                conf = float(row.get("confidence", 0))
            except (TypeError, ValueError):
                conf = 0.0
            if tid not in scope or tid in protected:
                continue
            if not rid or conf < 0.60:
                _record_receipt_review(existing_matches, tid, row, assessment_key)
                continue
            if tid in existing_matches:
                old_conf = _float_safe(existing_matches[tid].get("confidence"))
                if old_conf >= conf and _receipt_file_exists(existing_matches[tid].get("best_receipt")):
                    continue
            receipt_name = Path(rid).name if rid else "?"
            activity_log.emit(
                "cache",
                f"{tid[:12]}\u2026 \u2192 {receipt_name} ({int(conf * 100)}%)",
            )
            existing_matches[tid] = _automatic_match(rid, conf, str(row["reasoning"]), row)
            deterministic_ids.add(tid)

        if ai.mode == "openai" and not ai.api_key:
            rank_suggestions(targets, available_analyses, existing_matches, approved, aliases)
            self._save_matches_with_details(lines, analyses, existing_matches, ai)
        else:
            self._save_matching_results(existing_matches, analyses, target_ids=scope)
        det_updated = len(deterministic_ids)
        if ai.mode == "openai" and not ai.api_key:
            det_updated += self._pending_pair_count(targets, analyses)
        activity_log.emit("match", f"Deterministic complete: {det_updated} matched")

        # -- Phase 2: LLM for remaining --
        if ai.mode == "openai" and not ai.api_key:
            activity_log.emit("warning", f"Skipping AI matching. {ai.missing_key_message}")
            return {
                "deterministic_updated": det_updated,
                "llm_updated": 0,
                "total": len(lines),
                **input_notice,
            }
        matches, _ = self._active_receipt_links()
        unmatched: list[dict] = []
        for line in lines:
            lid = str(line.get("line_id", "")).strip()
            if not lid or lid in protected or line.get("manual_kind") == "mileage":
                continue
            m = matches.get(lid, {})
            conf = _float_safe(m.get("confidence"))
            if not _receipt_file_exists(m.get("best_receipt")) or conf < 0.60:
                unmatched.append(line)

        if not unmatched:
            self._save_matches_with_details(lines, analyses, matches, ai)
            if any(line.get("manual_kind") == "mileage" for line in lines):
                activity_log.emit("info", "Mileage drafts checked against printed trip dates and miles.")
            else:
                activity_log.emit("success", "All transactions already matched")
            return {
                "deterministic_updated": det_updated,
                "llm_updated": 0,
                "total": len(lines),
                **input_notice,
            }

        provider = "Qwen" if ai.mode == "local" else ai.label
        activity_log.emit("step", f"Phase 2 \u2014 Checking {len(unmatched)} transactions for eligible receipt candidates")

        from receipt_matching import match_one_expense_line_to_receipts

        llm_ids: set[str] = set()
        local_rereads: dict[tuple[str, str], dict[str, Any]] = {}
        printed_headers: dict[str, str] = {}
        model_requests = 0

        def _on_model_request(message: str) -> None:
            nonlocal model_requests
            model_requests += message.startswith(("Qwen:", "OpenAI:"))
            if on_status:
                on_status(message)
            else:
                activity_log.emit("llm", message)

        consecutive_connection_errors = 0
        _CONNECTION_ERROR_LIMIT = 3
        total_to_check = len(unmatched)
        activity_log.set_progress(0.0, f"0/{total_to_check} checked")
        for i, line in enumerate(unmatched):
            if activity_log.is_cancel_requested():
                activity_log.emit("info", "Cancelled by user")
                break
            lid = str(line.get("line_id", "")).strip()
            merchant = str(line.get("merchant_name", "")).strip() or "unknown"
            activity_log.mark_item_processing(lid)

            try:
                reserved_matches = matches
                if retained_proposals:
                    reserved_matches = matches | {
                        key: proposal for key, proposal in retained_proposals.items()
                        if not matches.get(key, {}).get("best_receipt")
                    }
                result = match_one_expense_line_to_receipts(
                    ai=ai,
                    app_dir=self.app_dir,
                    cancel_check=activity_log.is_cancel_requested,
                    line=line,
                    analyses=available_analyses,
                    reservations=receipt_reservations(
                        analyses, approved, reserved_matches, excluding=lid, include_low_confidence=line_ids is not None,
                    ),
                    transactions=lines,
                    merchant_aliases=aliases,
                    on_status=_on_model_request,
                    local_rereads=local_rereads,
                    printed_headers=printed_headers,
                )
                if ai.mode == "local" and activity_log.is_cancel_requested():
                    break
                consecutive_connection_errors = 0
                _record_ai_match(matches, lid, result, assessment_key)
                if result.get("best_receipt"):
                    rname = Path(str(result["best_receipt"])).name
                    rconf = float(result.get("confidence", 0))
                    activity_log.emit(
                        "llm",
                        f"\u2190 {merchant} \u2192 {rname} ({int(rconf * 100)}%)",
                    )
                    llm_ids.add(lid)
                else:
                    activity_log.emit("info", f"{merchant}: {result['reason']}")
            except LocalScanCancelled:
                break
            except Exception as exc:
                if ai.mode == "local":
                    raise
                exc_text = f"{exc!r}"
                is_connection_error = any(
                    kw in exc_text.upper()
                    for kw in ("CONNECTION", "SSL", "CERTIFICATE", "TLS", "TIMEOUT", "NETWORK")
                )
                if is_connection_error:
                    consecutive_connection_errors += 1
                else:
                    consecutive_connection_errors = 0

                activity_log.emit("error", f"LLM error for {merchant}: {exc}")

                if consecutive_connection_errors >= _CONNECTION_ERROR_LIMIT:
                    activity_log.mark_item_done(lid)
                    activity_log.emit(
                        "error",
                        f"Stopping — {_CONNECTION_ERROR_LIMIT} consecutive connection "
                        f"failures. Some corporate VPNs block {ai.label} API calls. "
                        "Disconnect from VPN and try again, or verify your API key "
                        "is valid in Settings.",
                    )
                    raise RuntimeError(
                        f"{ai.label} API unreachable ({_CONNECTION_ERROR_LIMIT} consecutive failures). "
                        "Your VPN may be blocking the connection. Disconnect from VPN "
                        "and try again, or check your API key in Settings."
                    ) from exc
            finally:
                activity_log.mark_item_done(lid)
            activity_log.set_progress((i + 1) / total_to_check, f"{i + 1}/{total_to_check} checked")

        if not activity_log.is_cancel_requested():
            rank_suggestions(unmatched, available_analyses, matches, approved, aliases)
        self._save_matches_with_details(lines, analyses, matches, ai)
        paired = self._pending_pair_count(unmatched, analyses)
        det_updated += paired
        if paired:
            noun = "payment" if paired == 1 else "payments"
            activity_log.emit("match", f"Review {paired} low-confidence split {noun} in Matching.")
        llm_updated = len(llm_ids)
        summary = {
            "deterministic_updated": det_updated,
            "llm_updated": llm_updated,
            "total": len(lines),
            **input_notice,
        }
        if not activity_log.is_cancel_requested():
            if ai.mode == "local":
                message = (
                    f"Qwen re-read {len(local_rereads)} original receipt(s), checked "
                    f"{model_requests - len(local_rereads)} shortlist(s), and linked {llm_updated} transaction(s)."
                )
                if on_status:
                    on_status(message)
                else:
                    activity_log.emit("info", message)
            if det_updated or llm_updated:
                activity_log.emit(
                    "success",
                    f"Pipeline complete \u2014 deterministic: {det_updated}, {provider}: {llm_updated}",
                )
            else:
                review_count = sum(
                    bool(matches.get(str(line["line_id"]).strip(), {}).get("review_receipts"))
                    for line in unmatched
                )
                unscanned_count = sum(receipt.scannable and not receipt.analyzed for receipt in self.get_receipts())
                missing_dates = sum(not (r.get("receipt_date") or r.get("transaction_date")) for r in available_analyses)
                notes = ["No new receipts were linked."]
                kept = sum(
                    _receipt_file_exists(matches.get(lid, {}).get("best_receipt"))
                    for line in lines if (lid := str(line.get("line_id") or "").strip())
                )
                if kept:
                    notes.append(f"Kept {kept} existing receipt link{'s' if kept != 1 else ''}.")
                if not model_requests:
                    notes.append(f"No candidates met the evidence requirements for {provider} to check.")
                if review_count:
                    notes.append(
                        f"Choose a receipt manually for {review_count} unmatched transaction{'s' if review_count != 1 else ''}."
                    )
                if unscanned_count:
                    notes.append(f"Scan the {unscanned_count} unreviewed receipt{'s' if unscanned_count != 1 else ''} and match again.")
                notes.extend(input_warnings)
                if missing_dates:
                    if missing_dates == 1:
                        notes.append("1 scanned receipt lacks a purchase date; review or rescan it.")
                    else:
                        notes.append(f"{missing_dates} scanned receipts lack a purchase date; review or rescan them.")
                notice = " ".join(notes)
                if on_status:
                    on_status(f"REVIEW REQUIRED: {notice}")
                else:
                    activity_log.emit("warning", notice)
                return {**summary, "notice": notice}
        return summary

    def rescan_lines_for_match(
        self, line_ids: list[str], on_status=None, *, ai: ReceiptAIConfig | None = None,
    ) -> dict[str, Any]:
        """Re-run deterministic + LLM matching for specific line IDs only."""
        from local_qwen import LocalScanCancelled
        from web.activity_log import activity_log
        from matching.pipeline import match_transactions_to_receipts
        from receipt_matching import match_one_expense_line_to_receipts

        log = on_status or (lambda message: activity_log.emit("info", message))
        lid_set = {str(x).strip() for x in line_ids if str(x).strip()}
        if not lid_set:
            return {"error": "No line IDs provided"}

        lines = self._matching_lines()
        history = self.history.list()
        inactive = inactive_receipt_filter(self.app_dir, history)
        analyses, missing_paths = self._matching_receipt_inputs(inactive)
        if not lines:
            return {"error": "No transactions loaded"}

        selected_lines = [l for l in lines if str(l.get("line_id", "")).strip() in lid_set]
        if not selected_lines:
            return {"error": "None of the specified lines found"}

        input_notice = _missing_receipt_result(len(missing_paths))
        if notice := input_notice.get("notice"):
            log(f"REVIEW REQUIRED: {notice}")
        lid_set = {str(line["line_id"]).strip() for line in selected_lines}
        matches, approved = self._active_receipt_links(inactive, checking=lid_set)
        kept = lid_set & _protected_receipt_lines(matches, approved)
        lid_set -= kept
        target_lines = [line for line in selected_lines if str(line["line_id"]).strip() in lid_set]
        total_selected = len(selected_lines)
        missing = sum(_receipt_missing_marked(matches[lid].get("reason")) for lid in kept)
        kept_summary = ", ".join(filter(None, (
            f"{len(kept) - missing} approved" if len(kept) > missing else "",
            f"{missing} marked missing" if missing else "",
        )))

        def progress(checked: int) -> None:
            done = checked + len(kept)
            label = (f"{done}/{total_selected} selected · {checked} checked · {kept_summary}" if kept else
                     f"{checked}/{total_selected} transactions checked")
            activity_log.set_progress(done / total_selected, label)

        progress(0)
        ai = ai or self.get_receipt_ai_config()
        if not target_lines:
            self._save_matches_with_details(selected_lines, analyses, matches, ai)
            progress(0)
            log(f"{total_selected} selected. Kept {kept_summary}. No rows needed rescanning.")
            return {"deterministic_updated": 0, "llm_updated": 0, **input_notice}
        if not analyses:
            classified = self._classify_without_receipts(selected_lines, matches, ai)
            if any(line.get("manual_kind") for line in target_lines):
                notice = "No available receipts have been scanned. Existing matches were not changed."
                log(f"REVIEW REQUIRED: {notice}")
                input_notice["notice"] = " ".join(filter(None, (input_notice.get("notice"), notice)))
                classified = True
            if classified:
                return {"deterministic_updated": 0, "llm_updated": 0, **input_notice}
            return {"error": "No available receipts have been scanned. Existing matches were not changed.", **input_notice}
        previous = {lid: matches.pop(lid) for lid in lid_set if lid in matches}

        reservations = receipt_reservations(analyses, approved, matches)
        total_to_check = len(target_lines)
        activity_log.emit("step", f"{total_selected} selected. Rescanning {total_to_check} transaction(s)."
                          + (f" Keeping {kept_summary}." if kept else ""))

        aliases = approved_merchant_aliases(lines, analyses, approved, history=history)
        with activity_log.processing(*lid_set):
            analyses, available_analyses = self._prepare_matching_receipts(
                target_lines, analyses, reservations, aliases, ai, on_status,
            )
            if activity_log.is_cancel_requested():
                return {"cancelled": True}
            det_results = match_transactions_to_receipts(
                target_lines, available_analyses, merchant_aliases=aliases, reservations=reservations,
            )
        assessment_key = _receipt_assessment_key(analyses)
        deterministic_ids: set[str] = set()
        mileage_ids = {line["line_id"] for line in target_lines if line.get("manual_kind") == "mileage"}
        for row in det_results:
            tid = str(row.get("transaction_id", "")).strip()
            rid = str(row.get("receipt_id") or "").strip()
            try:
                conf = float(row.get("confidence", 0))
            except (TypeError, ValueError):
                conf = 0.0
            if not tid or tid not in lid_set:
                continue
            if not rid or conf < 0.60:
                _record_receipt_review(matches, tid, row, assessment_key)
                continue
            matches[tid] = _automatic_match(rid, conf, str(row["reasoning"]), row)
            deterministic_ids.add(tid)

        llm_ids: set[str] = set()
        reviewed_ids: set[str] = set()
        model_scored = 0
        failed = 0
        local_rereads: dict[tuple[str, str], dict[str, Any]] = {}
        printed_headers: dict[str, str] = {}
        det_updated = len(deterministic_ids)
        rules_checked = det_updated + len(mileage_ids)
        progress(rules_checked)
        if ai.mode == "local" or ai.api_key:
            still_unmatched = [
                l for l in target_lines
                if l["line_id"] not in mileage_ids
                and not str(matches.get(str(l.get("line_id", "")).strip(), {}).get("best_receipt") or "").strip()
            ]
            consecutive_connection_errors = 0
            for line in still_unmatched:
                if activity_log.is_cancel_requested():
                    activity_log.emit("info", "Cancelled by user")
                    break
                lid = str(line.get("line_id", "")).strip()
                merchant = str(line.get("merchant_name", "")).strip() or "unknown"
                activity_log.mark_item_processing(lid)
                try:
                    result = match_one_expense_line_to_receipts(
                        ai=ai, app_dir=self.app_dir, cancel_check=activity_log.is_cancel_requested,
                        line=line, transactions=lines, merchant_aliases=aliases,
                        analyses=available_analyses,
                        reservations=receipt_reservations(analyses, approved, matches, excluding=lid),
                        on_status=on_status or (lambda msg: activity_log.emit("llm", msg)),
                        local_rereads=local_rereads,
                        printed_headers=printed_headers,
                    )
                    if ai.mode == "local" and activity_log.is_cancel_requested():
                        break
                    consecutive_connection_errors = 0
                    _record_ai_match(matches, lid, result, assessment_key)
                    reviewed_ids.add(lid)
                    if result.get("best_receipt"):
                        llm_ids.add(lid)
                    if result.get("best_receipt") or result.get("review_receipt_scores"):
                        model_scored += 1
                except LocalScanCancelled:
                    break
                except Exception as exc:
                    if ai.mode == "local":
                        raise
                    failed += 1
                    exc_text = f"{exc!r}"
                    is_conn = any(
                        kw in exc_text.upper()
                        for kw in ("CONNECTION", "SSL", "CERTIFICATE", "TLS", "TIMEOUT", "NETWORK")
                    )
                    if is_conn:
                        consecutive_connection_errors += 1
                    else:
                        consecutive_connection_errors = 0
                    activity_log.emit("error", f"LLM error for {merchant}: {exc}")
                    if consecutive_connection_errors >= 3:
                        activity_log.mark_item_done(lid)
                        raise RuntimeError(
                            f"{ai.label} API unreachable (3 consecutive failures). "
                            "Your VPN may be blocking the connection. Disconnect "
                            "from VPN and try again, or check your API key in Settings."
                        ) from exc
                finally:
                    activity_log.mark_item_done(lid)
                    progress(rules_checked + len(reviewed_ids))
        else:
            activity_log.emit("warning", f"Skipping AI matching. {ai.missing_key_message}")

        cancelled = activity_log.is_cancel_requested()
        if ai.mode == "local" and cancelled:
            for lid in lid_set - deterministic_ids - reviewed_ids - mileage_ids:
                if lid in previous:
                    matches[lid] = previous[lid]
                else:
                    matches.pop(lid, None)
        if not cancelled:
            rank_suggestions(target_lines, available_analyses, matches, approved, aliases)
        self._save_matches_with_details(selected_lines, analyses, matches, ai)
        paired = self._pending_pair_count(target_lines, analyses) if not cancelled else 0
        checked = rules_checked + len(reviewed_ids)
        if not cancelled and ai.mode == "openai" and not ai.api_key:
            checked = total_to_check
        progress(checked)
        llm_updated = len(llm_ids)
        provider = "Qwen" if ai.mode == "local" else ai.label
        state = "complete" if checked == total_to_check else "incomplete"
        report = (f"Rescan {state}: {total_selected} selected. Checked {checked}. Kept {kept_summary}. "
                  if kept else f"Rescan {state}: {checked}/{total_selected} transactions checked. ")
        if paired:
            det_updated += paired
            noun = "payment" if paired == 1 else "payments"
            report += f"{det_updated + llm_updated} linked. Review {paired} low-confidence split {noun} in Matching."
        else:
            report += (
                f"{det_updated} linked by rules; {provider} scored {model_scored} ({llm_updated} linked); "
                f"{len(reviewed_ids) - model_scored} had no qualifying receipt candidates."
            )
        if failed:
            report += f" {failed} could not be checked."
        if mileage_ids:
            report += f" Checked {len(mileage_ids)} mileage draft(s) against printed trip dates and miles."
        if on_status:
            log(f"REVIEW REQUIRED: {report}" if failed else report)
        else:
            category = "info" if cancelled else "success" if checked == total_to_check else "warning"
            activity_log.emit(category, report)
        return {"deterministic_updated": det_updated, "llm_updated": llm_updated, **input_notice}

    def run_llm_matching(self, on_status=None) -> dict[str, Any]:
        """Run OpenAI matching for unmatched transactions."""
        from receipt_matching import match_one_expense_line_to_receipts
        from web.activity_log import activity_log

        log = on_status or (lambda s: None)
        ai = self.get_receipt_ai_config()
        if ai.mode == "local":
            return {"error": "On-device mode does not send transactions to OpenAI."}
        if not ai.api_key:
            return {"error": ai.missing_key_message}

        lines, _ = load_expense_lines_cache(self.app_dir)
        history = self.history.list()
        inactive = inactive_receipt_filter(self.app_dir, history)
        analyses, _ = self._matching_receipt_inputs(inactive)
        matches, approved = self._active_receipt_links(inactive, checking={line["line_id"] for line in lines})
        aliases = approved_merchant_aliases(lines, analyses, approved, history=history)
        reservations = receipt_reservations(analyses, approved, matches)
        protected = _protected_receipt_lines(matches, approved)

        unmatched = []
        for line in lines:
            lid = str(line.get("line_id") or "").strip()
            if lid and lid not in protected and not _receipt_file_exists(matches.get(lid, {}).get("best_receipt")):
                unmatched.append(line)

        if not unmatched:
            return {"updated": 0, "message": "All lines already matched"}

        analyses, available_analyses = self._prepare_matching_receipts(unmatched, analyses, reservations, aliases, ai, on_status)
        updated_ids: set[str] = set()
        assessment_key = _receipt_assessment_key(analyses)
        consecutive_connection_errors = 0
        for i, line in enumerate(unmatched):
            if activity_log.is_cancel_requested():
                activity_log.emit("info", "Cancelled by user")
                break
            lid = str(line.get("line_id", "")).strip()
            log(f"Matching {i+1}/{len(unmatched)}: {line.get('merchant_name', 'unknown')}")
            try:
                result = match_one_expense_line_to_receipts(
                    ai=ai,
                    line=line,
                    analyses=available_analyses,
                    reservations=receipt_reservations(analyses, approved, matches, excluding=lid),
                    transactions=lines,
                    merchant_aliases=aliases,
                    on_status=log,
                )
                consecutive_connection_errors = 0
                _record_ai_match(matches, lid, result, assessment_key)
                if result.get("best_receipt"):
                    updated_ids.add(lid)
            except Exception as exc:
                exc_text = f"{exc!r}"
                is_conn = any(
                    kw in exc_text.upper()
                    for kw in ("CONNECTION", "SSL", "CERTIFICATE", "TLS", "TIMEOUT", "NETWORK")
                )
                if is_conn:
                    consecutive_connection_errors += 1
                else:
                    consecutive_connection_errors = 0
                log(f"Error matching {lid}: {exc}")
                if consecutive_connection_errors >= 3:
                    raise RuntimeError(
                        f"{ai.label} API unreachable (3 consecutive failures). "
                        "Your VPN may be blocking the connection. Disconnect "
                        "from VPN and try again, or check your API key in Settings."
                    ) from exc

        if not activity_log.is_cancel_requested():
            rank_suggestions(unmatched, available_analyses, matches, approved, aliases)
        self._save_matches_with_details(lines, analyses, matches, ai)
        return {"updated": len(updated_ids), "attempted": len(unmatched)}

    def _scan_receipt_files(
        self, paths: list[str], ai: ReceiptAIConfig, on_status: Callable[[str], None], *,
        on_each: Callable[[dict], bool] | None = None,
        on_receipt_status: Callable[[str, str], None] | None = None,
    ) -> list[dict]:
        from web.activity_log import activity_log

        total = len(paths)
        completed = 0
        needs_review = 0
        complete_fields = 0
        activity_log.set_receipt_scan_queue(paths)
        activity_log.set_progress(0.0, f"0/{total} scanned", phase="receipt_scan")

        def _on_start(path: str) -> None:
            from receipt_orientation import photo_turns

            activity_log.set_receipt_scan_state(path, "scanning")
            self._scan_rotations[path] = photo_turns(Path(path))

        def _on_scanned(parsed: dict[str, Any]) -> None:
            nonlocal completed, needs_review, complete_fields
            saved = on_each is None or on_each(parsed)
            activity_log.set_receipt_scan_state(parsed["source_file"], None)
            if not saved:
                return
            message, requires_review = _receipt_scan_outcome(parsed)
            completed += 1
            needs_review += requires_review
            complete_fields += bool(
                parsed.get("vendor") and parsed.get("receipt_date") and parsed.get("currency")
                and parsed.get("total_amount") is not None
            )
            activity_log.set_progress(completed / total, f"{completed}/{total} scanned", phase="receipt_scan")
            if on_receipt_status is not None:
                on_receipt_status(message, parsed["source_file"])
            else:
                on_status(message)

        try:
            if ai.mode == "local":
                from local_receipts import analyze_receipts_locally

                return analyze_receipts_locally(
                    paths, self.app_dir, on_status=on_status,
                    cancel_check=activity_log.is_cancel_requested, on_start=_on_start, on_each=_on_scanned,
                )
            from browser_automation import analyze_receipts_with_llm

            return analyze_receipts_with_llm(
                paths, ai.model, ai.api_key, on_status=on_status,
                cancel_check=activity_log.is_cancel_requested, on_start=_on_start, on_each=_on_scanned,
            )
        finally:
            self._scan_rotations.clear()
            activity_log.set_receipt_scan_queue([])
            on_status(
                f"Receipt scan results: {completed}/{total} scanned; "
                f"{complete_fields} with all key fields; {needs_review} requiring review."
            )

    def _discarded_scan_reason(
        self, source: str, batch: set[str], analyses: list[dict[str, Any]],
    ) -> str:
        inactive = inactive_receipt_filter(self.app_dir)
        if inactive(source):
            return "archived"
        library = self._receipt_library(
            inactive, state=load_receipt_state(self.app_dir), analyses=analyses, for_work=True,
        )
        if source not in batch or source not in library or not _receipt_file_exists(source):
            return "removed, submitted, or no longer available for scanning"
        return ""

    def analyze_receipts(
        self, on_status: Callable[[str], None] | None = None, *, ai: ReceiptAIConfig | None = None,
        on_receipt_status: Callable[[str, str], None] | None = None,
    ) -> dict[str, Any]:
        """Analyze unscanned receipts using the selected mode."""
        from web.activity_log import activity_log

        log = on_status or (lambda message: activity_log.emit("info", message))
        ai = ai or self.get_receipt_ai_config()
        if ai.mode == "openai" and not ai.api_key:
            return {"error": ai.missing_key_message}

        inactive = inactive_receipt_filter(self.app_dir)
        new_paths, missing = [], 0
        for path, analysis in self._receipt_library(inactive, for_work=True).items():
            if not _receipt_file_exists(path):
                missing += 1
            elif analysis is None:
                new_paths.append(path)
        input_notice = _missing_receipt_result(missing)
        if notice := input_notice.get("notice"):
            log(f"REVIEW REQUIRED: {notice}")
        if not new_paths:
            if not notice:
                log("No unscanned receipt files found.")
            return {"analyzed": 0, **input_notice}

        activity_log.emit("step", f"Analyzing {len(new_paths)} receipts using {ai.label}")
        batch = set(new_paths)
        saved = 0
        try:
            def _save_incremental(parsed: dict) -> bool:
                nonlocal saved
                source = parsed["source_file"]
                with self._state_lock:
                    current = load_analyses_snapshot(self.app_dir)
                    if not (discarded := self._discarded_scan_reason(source, batch, [])):
                        if not any(a.get("source_file") == source for a in current):
                            self._forget_unapproved_suggestions(source)
                            save_analyses_snapshot(self.app_dir, [*current, parsed])
                        saved += 1
                        return True
                log(f"REVIEW REQUIRED: Skipped scan result for {Path(source).name} because it was {discarded}.")
                return False

            self._scan_receipt_files(
                new_paths, ai, log, on_each=_save_incremental, on_receipt_status=on_receipt_status,
            )
            return {"analyzed": saved, **input_notice}
        except Exception as exc:
            reason = (local_resource_message(exc) or str(exc)) if ai.mode == "local" else str(exc)
            activity_log.emit("error", f"Receipt analysis failed: {reason}")
            return {"error": reason, **input_notice}

    @staticmethod
    def _receipt_import_destination(import_dir: Path, filename: str, unavailable: Callable[[str], bool]) -> Path:
        dest = import_dir / filename
        stem, suffix = dest.stem, dest.suffix
        i = 1
        while dest.exists() or unavailable(str(dest)):
            dest = import_dir / f"{stem}_{i}{suffix}"
            i += 1
        return dest

    def _receipt_import_exclusions(self, state: dict[str, Any]) -> Callable[[str], bool]:
        inactive = inactive_receipt_filter(self.app_dir)
        reserved = _removed_receipt_keys(state)
        reserved.update(receipt_path_key(path) for path in _receipt_state_paths(state, "receipt_paths"))
        reserved.update(
            receipt_path_key(path) for row in load_analyses_snapshot(self.app_dir)
            if (path := str(row.get("source_file") or "").strip())
        )
        reserved.update(self._get_used_receipt_map())
        return lambda path: inactive(path) or receipt_path_key(path) in reserved

    def import_receipt_files(self, file_paths: list[str]) -> int:
        """Copy receipt files into the managed import directory."""
        import_dir = self.app_dir / _RECEIPT_IMPORTS_DIR
        import_dir.mkdir(parents=True, exist_ok=True)
        emails = [Path(fp) for fp in file_paths if Path(fp).suffix.lower() == ".eml"]
        imported_emails = sum(len(self.import_email_content(p.read_bytes())) for p in emails
                              if p.is_file() and p.stat().st_size <= 32 * 1024 * 1024)
        new_paths: list[str] = []
        with self._state_lock:
            state = load_receipt_state(self.app_dir)
            unavailable = self._receipt_import_exclusions(state)
            for fp in file_paths:
                src = Path(fp)
                if not src.is_file() or src.suffix.lower() == ".eml":
                    continue
                dest = self._receipt_import_destination(import_dir, src.name, unavailable)
                shutil.copy2(src, dest)
                new_paths.append(str(dest))
            if new_paths:
                state["receipt_paths"] = [*_receipt_state_paths(state, "receipt_paths"), *new_paths]
                atomic_write_json(self.app_dir / "state.json", state)
        return len(new_paths) + imported_emails

    def import_email_content(self, content: bytes) -> list[str]:
        from receipt_email import email_documents

        return [path for name, data in email_documents(content)
                if (path := self.import_uploaded_content(name, data))]

    def import_uploaded_content(self, filename: str, content: bytes) -> str | None:
        """Write uploaded bytes into receipt-imports and register in state.json.

        Returns the destination path on success, or None on failure.
        """
        import_dir = self.app_dir / _RECEIPT_IMPORTS_DIR
        import_dir.mkdir(parents=True, exist_ok=True)

        with self._state_lock:
            state = load_receipt_state(self.app_dir)
            dest = self._receipt_import_destination(import_dir, filename, self._receipt_import_exclusions(state))
            dest.write_bytes(content)
            state["receipt_paths"] = [*_receipt_state_paths(state, "receipt_paths"), str(dest)]
            atomic_write_json(self.app_dir / "state.json", state)
        return str(dest)

    def remove_used_receipts(self) -> int:
        """Remove receipts that have been attached to a submitted Oracle expense report.

        Removes them from receipt_analyses_snapshot.json and state.json
        receipt_paths so they no longer appear on the Documents page.
        The actual files are kept on disk (the report already references them).
        """
        return self.remove_receipts(list(self._get_used_receipt_map()))

    def rescan_receipts(
        self, source_files: list[str], on_status: Callable[[str], None] | None = None, *,
        ai: ReceiptAIConfig | None = None, on_receipt_status: Callable[[str, str], None] | None = None,
    ) -> dict[str, Any]:
        """Force re-analyze specific receipt files using the selected mode."""
        from web.activity_log import activity_log

        log = on_status or (lambda message: activity_log.emit("info", message))
        ai = ai or self.get_receipt_ai_config()
        if ai.mode == "openai" and not ai.api_key:
            return {"error": ai.missing_key_message}

        inactive = inactive_receipt_filter(self.app_dir)
        source_files = list(dict.fromkeys(source_files))
        library = self._receipt_library(inactive, for_work=True)
        active = [p for p in source_files if p in library]
        archived_count = sum(inactive(p) for p in source_files)
        dropped_count = len(source_files) - len(active) - archived_count
        exclusions = []
        if archived_count:
            exclusions.append(f"Skipped {archived_count} archived receipt(s). Re-add them in Documents before rescanning.")
        if dropped_count:
            exclusions.append(f"Skipped {dropped_count} receipt(s) already submitted or no longer in Documents.")
        for message in exclusions:
            log(f"REVIEW REQUIRED: {message}")
        if exclusions and not active:
            return {"error": " ".join(exclusions)}

        valid = [p for p in active if _receipt_file_exists(p)]
        input_notice = _missing_receipt_result(len(active) - len(valid))
        if notice := input_notice.get("notice"):
            log(f"REVIEW REQUIRED: {notice}")
        if not valid:
            log("No valid files to rescan.")
            return {"rescanned": 0, **input_notice}

        log(f"Rescanning {len(valid)} receipt(s) using {ai.label}...")
        batch = set(valid)
        saved: set[str] = set()

        def _save_rescan(parsed: dict) -> bool:
            source = parsed["source_file"]
            with self._state_lock:
                existing = load_analyses_snapshot(self.app_dir)
                if not (discarded := self._discarded_scan_reason(source, batch, existing)):
                    kept = [a for a in existing if str(a.get("source_file", "")).strip() != source]
                    self._forget_unapproved_suggestions(source)
                    save_analyses_snapshot(self.app_dir, [*kept, parsed])
                    saved.add(source)
                    return True
            log(f"REVIEW REQUIRED: Skipped rescan result for {Path(source).name} because it was {discarded}.")
            return False

        error = None
        try:
            self._scan_receipt_files(valid, ai, log, on_each=_save_rescan, on_receipt_status=on_receipt_status)
        except Exception as exc:
            error = (local_resource_message(exc) or str(exc)) if ai.mode == "local" else str(exc)

        with self._state_lock:
            inactive = inactive_receipt_filter(self.app_dir)
            state = load_receipt_state(self.app_dir)
            pending = set(_receipt_state_paths(state, _PENDING_RECEIPT_RESCANS))
            # Files without older results already remain eligible for Scan Unreviewed.
            library = self._receipt_library(inactive, state=state, for_work=True)
            unfinished = {
                p for p in batch - saved if library.get(p) is not None and _receipt_file_exists(p)
            }
            remaining = (pending | unfinished) - saved
            if remaining != pending:
                if remaining:
                    state[_PENDING_RECEIPT_RESCANS] = sorted(remaining)
                else:
                    state.pop(_PENDING_RECEIPT_RESCANS, None)
                atomic_write_json(self.app_dir / "state.json", state)
        if unfinished:
            log(f"REVIEW REQUIRED: {len(unfinished)} unfinished. Use Resume Rescan in Documents to continue.")
        if error is not None:
            return {"error": error, **input_notice}
        return {"rescanned": len(saved), **input_notice}

    def _forget_unapproved_suggestions(self, source_file: str) -> None:
        """Called under the state lock when a scan is replaced or corrected."""
        matches = load_receipt_line_matches(self.app_dir)
        approved = load_approved_matches(self.app_dir)
        obsolete = [
            lid for lid, row in matches.items()
            if lid not in approved and (
                (row.get("auto_matched") and row.get("best_receipt") == source_file)
                or (not row.get("best_receipt") and source_file in (row.get("review_receipts") or []))
            )
        ]
        if obsolete:
            for lid in obsolete:
                del matches[lid]
            save_receipt_line_matches(self.app_dir, matches)

    def update_receipt_fields(self, source_file: str, updates: dict[str, Any]) -> bool:
        """Update specific fields on a receipt's analysis entry and persist."""
        with self._state_lock:
            if inactive_receipt_filter(self.app_dir)(source_file):
                return False
            analyses = load_analyses_snapshot(self.app_dir)
            for a in analyses:
                if str(a.get("source_file", "")).strip() == source_file:
                    if "vendor" in updates:
                        a["vendor_edited"] = True
                        a.pop("vendor_from_header", None)
                        a.pop("vendor_conflict", None)
                    if "vendor" in updates and updates["vendor"] != a.get("vendor"):
                        a.pop("vendor_english", None)
                    if "receipt_date" in updates:
                        a.pop("date_from_enhanced_ocr", None)
                        a.pop("date_basis", None)
                        a.pop("filename_date", None)
                        a.pop("date_conflict", None)
                        a.pop("date_month_day", None)
                        day = str(updates["receipt_date"] or "").strip()
                        if day and not _valid_manual_day(day):
                            return False
                        updates = {**updates, "receipt_date": day, "transaction_date": day, "date_edited": True,
                                   "date_source": "edited"}
                    if "currency" in updates and updates["currency"] != a.get("currency"):
                        a.pop("currency_inferred", None)
                    if "total_amount" in updates and updates["total_amount"] != a.get("total_amount"):
                        a.pop("total_reconciled", None)
                        a.pop("total_from_closeup", None)
                    a.update(updates)
                    self._forget_unapproved_suggestions(source_file)
                    save_analyses_snapshot(self.app_dir, analyses)
                    return True
        return False

    def clear_receipt_analyses(self, source_files: list[str] | None = None) -> bool:
        """Clear selected or all active scans without removing receipt files or links."""
        state_path = self.app_dir / "state.json"
        selected = None if source_files is None else set(source_files)
        with self._state_lock:
            state = load_receipt_state(self.app_dir)
            paths = state.get("receipt_paths", [])
            if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
                raise ValueError("Invalid saved receipt paths.")

            analyses = load_analyses_snapshot(self.app_dir)
            inactive = inactive_receipt_filter(self.app_dir)
            removed = _removed_receipt_keys(state)
            library = self._receipt_library(inactive, state=state, analyses=analyses)

            def in_scope(path: str) -> bool:
                return (selected is None or path in selected) and not inactive(path)

            kept, cleared = [], []
            for analysis in analyses:
                path = str(analysis.get("source_file") or "").strip()
                if in_scope(path):
                    if path in library:
                        cleared.append(path)
                else:
                    kept.append(analysis)
            # Preserve legitimate legacy receipts without promoting old managed scan records.
            next_state = dict(state)
            kept_paths = list(dict.fromkeys([
                *(path for path in paths if receipt_path_key(path) not in removed), *cleared,
            ]))
            if kept_paths != paths:
                next_state["receipt_paths"] = kept_paths
            if selected is None:
                next_state.pop("analyses", None)
                next_state.pop(_PENDING_RECEIPT_RESCANS, None)
            else:
                legacy = state.get("analyses")
                if isinstance(legacy, list):
                    next_state["analyses"] = [
                        a for a in legacy if not isinstance(a, dict)
                        or not in_scope(str(a.get("source_file") or "").strip())
                    ]
                    if not next_state["analyses"]:
                        next_state.pop("analyses")
                pending = _receipt_state_paths(state, _PENDING_RECEIPT_RESCANS)
                remaining = [path for path in pending if not in_scope(path)]
                if remaining != pending:
                    if remaining:
                        next_state[_PENDING_RECEIPT_RESCANS] = remaining
                    else:
                        next_state.pop(_PENDING_RECEIPT_RESCANS, None)
            state_changed = next_state != state
            if state_changed:
                atomic_write_json(state_path, next_state)
            if len(kept) != len(analyses):
                save_analyses_snapshot(self.app_dir, kept)
                return True
            return state_changed

    def remove_receipts(self, source_files: list[str], *, delete_files: bool = False) -> int:
        """Remove specified receipts from the documents view.

        Keep files by default. Clear saved links to missing or deleted originals,
        and leave entries whose files could not be deleted available for retry.
        """
        if not source_files:
            return 0
        with self._state_lock:
            analyses = load_analyses_snapshot(self.app_dir)
            state = load_receipt_state(self.app_dir)
            registered = _receipt_state_paths(state, "receipt_paths")
            known = set(registered) | {str(a.get("source_file") or "").strip() for a in analyses}
            inactive = inactive_receipt_filter(self.app_dir) if delete_files else None
            if inactive is not None:
                active = self._receipt_library(inactive, state=state, analyses=analyses)
                source_files = [path for path in dict.fromkeys(source_files) if path in active]
            path_keys = {path: receipt_path_key(path) for path in source_files if path.strip()}
            removed_keys = set(path_keys.values())
            paths_to_remove = {p for p in known if p and receipt_path_key(p) in removed_keys}
            if not paths_to_remove:
                return 0

            deletion_errors: list[tuple[str, OSError]] = []
            deleted_keys: set[str] = set()
            if delete_files:
                from receipt_matching import decode_receipt_path

                known_keys = {path: receipt_path_key(path) for path in paths_to_remove}
                for path, key in path_keys.items():
                    try:
                        Path(decode_receipt_path(path)).expanduser().unlink(missing_ok=True)
                    except OSError as exc:
                        deletion_errors.append((path, exc))
                    else:
                        deleted_keys.add(key)
                removed_keys.difference_update(path_keys[path] for path, _ in deletion_errors)
                paths_to_remove = {path for path in paths_to_remove if known_keys[path] in removed_keys}
            if deletion_errors:
                path, error = deletion_errors[0]
                message = f"Could not delete {Path(path).name} ({error.strerror or error})."
                if len(deletion_errors) > 1:
                    message += f" {len(deletion_errors)} receipt files could not be deleted in total."
                if not paths_to_remove:
                    raise OSError(message) from error

            unavailable = (deleted_keys & removed_keys) | {path for path in removed_keys if not _receipt_file_exists(path)}
            if unavailable:
                inactive = inactive or inactive_receipt_filter(self.app_dir)

                def missing_removed(path: str) -> bool:
                    return bool(path and (
                        receipt_path_key(path) in unavailable or (delete_files and path in paths_to_remove)
                    ))

                matches = load_receipt_line_matches(
                    self.app_dir, inactive_receipt=lambda path: missing_removed(path) or inactive(path),
                )
                if _exclude_receipt_paths(
                    matches, missing_removed, reason="The previously matched receipt was removed.",
                ):
                    save_receipt_line_matches(self.app_dir, matches)
                approved = load_approved_matches(self.app_dir)
                kept_approvals = {
                    lid: match for lid, match in approved.items() if not missing_removed(str(match.get("source_file") or ""))
                }
                if kept_approvals != approved:
                    save_approved_matches(self.app_dir, kept_approvals)

            def keep(row: object) -> bool:
                if not isinstance(row, dict):
                    return True
                path = str(row.get("source_file") or "").strip()
                return not path or (path not in paths_to_remove and receipt_path_key(path) not in removed_keys)
            kept = [row for row in analyses if keep(row)]
            legacy = state.get("analyses")
            if isinstance(legacy, list):
                state["analyses"] = [row for row in legacy if keep(row)]
            for key in ("receipt_paths", _PENDING_RECEIPT_RESCANS):
                paths = state.get(key)
                if isinstance(paths, list):
                    state[key] = [p for p in paths if p not in paths_to_remove]
            assignments = state.get("receipt_report_assignments", {})
            if isinstance(assignments, dict):
                state["receipt_report_assignments"] = {
                    k: v for k, v in assignments.items() if k not in paths_to_remove
                }
            # Retire the path so unfinished scans cannot populate a later import.
            state[_REMOVED_RECEIPT_PATHS] = sorted(
                paths_to_remove.union(_receipt_state_paths(state, _REMOVED_RECEIPT_PATHS))
            )
            atomic_write_json(self.app_dir / "state.json", state, indent=2, ensure_ascii=False)
            if len(kept) < len(analyses):
                save_analyses_snapshot(self.app_dir, kept)

            if deletion_errors:
                raise OSError(message) from error

        return len(paths_to_remove)

    # ------------------------------------------------------------------
    # Receipt ↔ report direct assignments
    # ------------------------------------------------------------------

    def get_receipt_report_assignments(self) -> dict[str, str]:
        """Return {source_file: report_id} for receipts directly assigned to a report."""
        state_path = self.app_dir / "state.json"
        if not state_path.exists():
            return {}
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        raw = state.get("receipt_report_assignments", {})
        return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}

    def assign_receipts_to_report(self, source_files: list[str], report_id: str) -> None:
        """Associate receipt files with a report for its History snapshot."""
        if not source_files or not report_id:
            return
        def _assign(state: dict) -> None:
            assignments: dict[str, str] = state.get("receipt_report_assignments", {})
            if not isinstance(assignments, dict):
                assignments = {}
            for sf in source_files:
                assignments[sf] = report_id
            state["receipt_report_assignments"] = assignments
        self._update_state_json(_assign)

    # ------------------------------------------------------------------
    # Transaction scraping (Playwright / Oracle)
    # ------------------------------------------------------------------

    def scrape_needs_scope_confirmation(self) -> bool:
        lines, meta = load_expense_lines_cache(self.app_dir)
        return bool(lines) and meta.get("oracle_scope") is None

    def run_scrape(
        self, *, on_status: Callable[[str], None] | None = None,
        on_recovery: OracleRecovery | None = None,
        confirm_legacy_scope: bool = False,
        browser_window: BrowserWindow | None = None,
    ) -> dict[str, int]:
        """Refresh the active transaction cache only after a complete Oracle scrape."""
        from browser.scraper import TransactionScraper
        from web.activity_log import activity_log

        raw = self._load_settings_raw()
        portal_url = (raw.get("legacy_url") or "").strip()
        approver = (raw.get("approver") or "").strip()

        if not portal_url:
            raise RuntimeError(
                "Portal URL not configured. Set it in Settings before scraping."
            )
        if not approver:
            raise RuntimeError(
                "Oracle approver not configured. Set the approver display name in Settings."
            )

        scraper = TransactionScraper(
            on_status=on_status, nav_menu_label=raw.get("nav_menu_label", ""),
            on_recovery=on_recovery, get_approver=self._get_oracle_approver,
            cancel_check=activity_log.is_cancel_requested,
            browser_window=browser_window,
        )
        rows, oracle_scope = scraper.scrape(portal_url, approver)
        with self._state_lock:
            if activity_log.is_cancel_requested():
                raise OracleOperationCancelled("Oracle operation cancelled.")
            return reconcile_scraped_transactions(
                self.app_dir, rows, oracle_scope=oracle_scope, confirm_legacy_scope=confirm_legacy_scope,
            )

    # ------------------------------------------------------------------
    # Submission state (persists CDP URL for resume-on-failure)
    # ------------------------------------------------------------------

    def _submission_state_path(self) -> Path:
        return self.app_dir / "submission_state.json"

    def _load_submission_state(self) -> dict[str, Any] | None:
        p = self._submission_state_path()
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _save_submission_state(self, state: dict[str, Any]) -> None:
        atomic_write_json(self._submission_state_path(), state)

    def _clear_submission_state(self) -> None:
        p = self._submission_state_path()
        p.unlink(missing_ok=True)

    def _submission_state_for_report(self, report_id: str) -> dict[str, Any] | None:
        state = self._load_submission_state()
        return state if state and state.get("report_id") == report_id else None

    def get_pending_submission(self, report_id: str) -> dict[str, Any] | None:
        """Return the incomplete submission state for *report_id*, or None."""
        state = self._submission_state_for_report(report_id)
        return state if state and not state.get("completed") else None

    def confirmed_oracle_report_number(self, report_id: str) -> str:
        state = self._submission_state_for_report(report_id) or {}
        result = state.get("result", {})
        if state.get("completed") and result.get("submitted") is True:
            number = result.get("oracle_report_number")
            return number if isinstance(number, str) else ""
        return ""

    def discard_pending_submission(self, report_id: str) -> None:
        """Clear the pending submission state for *report_id*."""
        pending = self.get_pending_submission(report_id)
        if pending:
            self._clear_submission_state()

    # ------------------------------------------------------------------
    # Submission automation
    # ------------------------------------------------------------------

    def _record_report_autofill(
        self, report_id: str, assisted_receipts: dict[str, str], applied_line_ids: set[str],
    ) -> None:
        credited = assisted_receipts.keys() & applied_line_ids
        if not credited:
            return
        with self._state_lock:
            matches = load_receipt_line_matches(self.app_dir)
            changed = False
            for lid in credited:
                match = matches.get(lid, {})
                if match.get("auto_matched") is True and match.get("best_receipt") == assisted_receipts[lid]:
                    match["autofilled_for_report"] = report_id
                    changed = True
            if changed:
                save_receipt_line_matches(self.app_dir, matches)

    def run_submission(
        self,
        report_id: str,
        *,
        on_status: Callable[[str], None] | None = None,
        on_recovery: OracleRecovery | None = None,
        confirm_partial: Callable[[CardSelectionReview], bool] | None = None,
        choose_draft: OracleDraftChooser | None = None,
        include_cash: bool = True,
        include_mileage: bool = True,
        oracle_report_number: str = "",
        oracle_report_name: str = "",
        start_new_draft: bool = False,
        manual_only: bool = False,
    ) -> dict[str, Any]:
        """Prepare the selected card charges and eligible cash/mileage in one Oracle draft.

        If a previous submission attempt for the same report left a browser
        window open, this method will attempt to reconnect and resume the
        wizard from where it stopped.  If reconnection fails or the wizard
        state cannot be determined, the browser is closed and the flow
        starts from Oracle's report list. An earlier draft is matched by Oracle
        report number when known, or by its exact purpose.
        """
        from browser.submitter import ReportSubmitter, SubmissionLine, SubmissionPayload, shorten_oracle_purpose
        from browser.manual_entry import ManualSubmissionLine

        raw = self._load_settings_raw()
        portal_url = (raw.get("legacy_url") or "").strip()
        approver = (raw.get("approver") or "").strip()

        if not portal_url:
            raise RuntimeError("Portal URL not configured. Set it in Settings before submitting.")
        if not approver:
            raise RuntimeError(
                "Oracle approver not configured. Set the approver display name in Settings."
            )
        oracle_report_number = oracle_report_number.strip().upper()
        if oracle_report_number and not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{0,39}", oracle_report_number):
            raise RuntimeError("Enter the exact Oracle report number using only letters, numbers, and hyphens.")
        if start_new_draft and oracle_report_number:
            raise RuntimeError("Choose either an Oracle report number or Start a new Oracle draft.")
        lines_cache, _ = load_expense_lines_cache(self.app_dir)
        scope = self._submission_scope(report_id, lines_cache)
        if scope is None:
            raise RuntimeError("Report not found.")

        scope_name, line_ids = scope
        manual_only = manual_only or not line_ids
        if manual_only and oracle_report_number:
            raise RuntimeError("Clear the Oracle report number to prepare a cash/mileage-only draft.")

        lines_by_id = {
            str(line.get("line_id") or "").strip(): line for line in lines_cache
        }
        matches, approved = self._active_receipt_links(include_manual=False)
        options = _clean_expense_type_options(raw.get("portal_expense_types"))
        history = self._purchase_history()
        memory = history.legacy(load_vendor_expense_types_flat(self.app_dir))

        submission_lines: list[SubmissionLine] = []
        assisted_receipts: dict[str, str] = {}
        missing_type = 0
        for lid in sorted(set() if manual_only else line_ids):
            line = lines_by_id.get(lid, {})
            merchant = str(line.get("merchant_name", "")).strip()
            if not merchant:
                continue

            m = matches.get(lid, {})
            is_missing = _receipt_missing_marked(m.get("reason"))
            accepted = _approved_receipt_match(m, approved.get(lid, {}))
            receipt_path = None if is_missing else accepted.get("best_receipt")
            if not is_missing and not _receipt_file_exists(receipt_path):
                continue

            accepted = _history_details(history, line, accepted, options)
            expense_type = _transaction_type(line, accepted, options, memory)
            if not expense_type:
                missing_type += 1
                continue
            if not is_missing and receipt_path and accepted.get("auto_matched") is True:
                if Path(receipt_path).expanduser().is_file():
                    assisted_receipts[lid] = receipt_path
            page_index = line.get("page_index")
            row_index = line.get("row_index")
            submission_lines.append(SubmissionLine(
                line_id=lid,
                merchant_name=merchant,
                transaction_date=str(line.get("transaction_date", "") or "").strip(),
                amount=str(line.get("amount", "") or "").strip(),
                currency=str(line.get("currency", "") or "").strip(),
                expense_type=expense_type,
                description=_transaction_description(line, accepted),
                description_overridden=isinstance(line.get("description_override"), str),
                receipt_path=receipt_path,
                receipt_missing=is_missing,
                scrape_issue=line.get("scrape_issue", ""),
                page_index=page_index if isinstance(page_index, int) else None,
                row_index=row_index if isinstance(row_index, int) else None,
            ))

        if missing_type:
            raise RuntimeError(f"{missing_type} transaction(s) have no expense type. Rerun matching before submitting.")
        if not submission_lines and not manual_only:
            raise RuntimeError("Report has no transactions ready to submit.")

        manual_lines: list[ManualSubmissionLine] = []
        if include_cash or include_mileage:
            try:
                entries = self.list_submission_manual_drafts(report_id)
            except (ValueError, OSError) as exc:
                raise RuntimeError(f"Could not load cash and mileage drafts. No Oracle draft was changed. {exc}") from exc
            manual_lines = [
                ManualSubmissionLine(
                    id=row.id, kind=row.kind, date=row.date,
                    description=row.description, amount=row.amount, currency=row.currency,
                    merchant=row.merchant, expense_type=row.expense_type, miles=row.miles,
                    exchange_rate=row.exchange_rate,
                )
                for row in entries
                if (include_cash and row.kind == "cash") or (include_mileage and row.kind == "mileage")
            ]
        if manual_only and not manual_lines:
            raise RuntimeError("Choose at least one available cash or mileage draft.")

        previous = self._submission_state_for_report(report_id)
        pending = previous if previous and not previous.get("completed") else None
        if previous and bool(previous.get("manual_only")) != manual_only:
            if pending:
                raise RuntimeError("Use Discard & Start Fresh before changing which expense kinds to submit.")
            previous = None
        if start_new_draft:
            if pending:
                raise RuntimeError("Use Discard & Start Fresh before starting a new Oracle draft.")
            previous = None
        previous_number = previous.get("oracle_report_number", "") if previous else ""
        same_target = not (oracle_report_number and previous_number and oracle_report_number != previous_number)
        if pending and not same_target:
            raise RuntimeError("Use Discard & Start Fresh before opening a different Oracle report.")
        resume_cdp_url = (
            pending.get("cdp_url") if pending and (not oracle_report_number or oracle_report_number == previous_number)
            else None
        )

        named_report = report_id not in ("", UNCATEGORIZED_REPORT_ID)
        line_selection = {
            "card_line_ids": [line.line_id for line in submission_lines],
            "manual_line_ids": sorted(line.id for line in manual_lines),
        }
        state: dict[str, Any] = {"report_id": report_id, "line_selection": line_selection}
        pending_manual_ids = (pending or {}).get("line_selection", {}).get("manual_line_ids")
        if pending_manual_ids is not None and pending_manual_ids != line_selection["manual_line_ids"]:
            raise RuntimeError("Use Discard & Start Fresh before changing the cash/mileage selection.")
        if manual_only:
            state["manual_only"] = True
            if previous and not pending and previous.get("line_selection") != line_selection:
                raise RuntimeError("Review the previous cash/mileage draft, then choose Start a new Oracle draft.")
        new_report_name = shorten_oracle_purpose(
            f"{oracle_report_name.strip() or scope_name} - {date.today().isoformat()}"
        )
        report_name = new_report_name
        target_number = oracle_report_number or (previous_number if named_report else "")
        previous_name = previous.get("report_name") if previous else None
        previous_result = previous.get("result", {}) if previous else {}
        require_existing_report = find_existing_report = bool(target_number)
        if named_report:
            if same_target and isinstance(previous_name, str) and previous_name.strip() and (
                pending or previous_result.get("saved") is True
            ):
                report_name = previous_name
                find_existing_report = True
                require_existing_report = require_existing_report or pending is None
        else:
            previous_selection = previous.get("line_selection", {}) if previous else {}
            saved_ids = set(previous_selection.get("card_line_ids", [])) - set(
                previous_result.get("excluded_card_line_ids", [])
            )
            includes_saved_draft = (
                previous_selection == line_selection if manual_only
                else bool(saved_ids) and saved_ids.issubset(line_selection["card_line_ids"])
            )
            if previous and same_target and (pending or includes_saved_draft):
                if not isinstance(previous_name, str) or not previous_name.strip() or (
                    pending and previous_selection != line_selection
                ):
                    raise RuntimeError(
                        "The previous Oracle draft or its selected items could not be verified. "
                        "Check Update Expense Reports in Oracle before preparing another draft."
                        + (" Use Discard & Start Fresh to change the selection." if pending else "")
                    )
                report_name = previous_name
                target_number = oracle_report_number or previous_number
                require_existing_report = bool(target_number) or pending is None
                find_existing_report = True

        # A failed run can reconnect after Step 2. Reopening a saved draft
        # starts earlier and rechecks availability for the whole selection.
        excluded = set(pending.get("excluded_card_line_ids", [])) if pending else set()
        draft_lines = [line for line in submission_lines if line.line_id not in excluded]
        if (not draft_lines and not manual_only) or not excluded.issubset(line_ids):
            raise RuntimeError("Could not verify the previous card selection. Use Discard & Start Fresh.")
        payload = SubmissionPayload(
            report_name=report_name, approver=approver, lines=draft_lines, manual_lines=manual_lines,
            confirm_partial=None if named_report else confirm_partial,
            require_existing_report=require_existing_report,
            oracle_report_number=target_number,
            new_report_name=new_report_name,
            find_existing_report=find_existing_report,
            choose_draft=None if oracle_report_number or (pending and target_number) else choose_draft,
            manual_only=manual_only,
        )

        def draft_identity() -> dict[str, str]:
            identity = {"report_name": payload.report_name}
            if payload.oracle_report_number:
                identity["oracle_report_number"] = payload.oracle_report_number
            return identity

        def excluded_ids() -> list[str]:
            if manual_only:
                return sorted(line_ids)
            kept = {line.line_id for line in payload.lines}
            return [line.line_id for line in submission_lines if line.line_id not in kept]

        submitter = ReportSubmitter(
            on_status=on_status, nav_menu_label=raw.get("nav_menu_label", ""),
            on_recovery=on_recovery, get_approver=self._get_oracle_approver,
        )
        if pending is None and not require_existing_report and self.shares_anonymous_usage():
            report_submission_start(
                self.app_dir, report_id if named_report else f"draft:{_uuid.uuid4().hex}",
                estimated_minutes=_estimate_impact_minutes(len(assisted_receipts), int(bool(assisted_receipts))),
            )
        try:
            result = submitter.submit(
                portal_url,
                payload,
                resume_cdp_url=resume_cdp_url,
            )
            if result.get("submitted") is True and named_report:
                omitted = sorted(line_ids - {line.line_id for line in payload.lines})
            else:
                omitted = excluded_ids()
            if manual_only:
                result["manual_only"] = True
            if omitted:
                result["excluded_card_line_ids"] = omitted
            result.setdefault("manual_expenses", {"entered": [], "warnings": [], "oracle_amounts": {}})
            self._save_submission_state({
                **state,
                **draft_identity(),
                "cdp_url": submitter._cdp_http_url,
                "completed": True,
                "result": result,
            })
            if named_report:
                # Retain per-report exclusions even when another draft replaces
                # submission_state.json before the user marks this one submitted.
                with self._state_lock:
                    groups = load_expense_report_groups(self.app_dir)
                    group = groups.get(report_id)
                    if group is not None:
                        not_prepared = omitted
                        if manual_only or result.get("submitted") is True:
                            not_prepared = sorted(set(group["line_ids"]) - {line.line_id for line in payload.lines})
                        if group.get("excluded_card_line_ids", []) != not_prepared:
                            group["excluded_card_line_ids"] = not_prepared
                            save_expense_report_groups(self.app_dir, groups)
                try:
                    self._record_report_autofill(report_id, assisted_receipts, set(result.get("card_expense_details", {})))
                except OSError as exc:
                    from web.activity_log import activity_log
                    activity_log.emit("warning", f"Could not record the local time estimate for this report: {exc}")
            return result
        except (OracleOperationCancelled, OracleDraftNotVerified):
            raise
        except Exception as exc:
            cdp_url = getattr(submitter, "_cdp_http_url", None)
            # Keep the known draft identity if a later attempt could not reopen it.
            if cdp_url and (not payload.require_existing_report or payload.oracle_report_number != target_number):
                self._save_submission_state({
                    **state,
                    **draft_identity(),
                    "cdp_url": cdp_url,
                    "completed": False,
                    "excluded_card_line_ids": excluded_ids(),
                    "error": str(exc),
                })
            raise
        finally:
            # Persist the portal's real expense-type labels if they were
            # captured during Step 3 (helps future classification/matching).
            scraped = getattr(submitter, "scraped_expense_type_options", []) or []
            if scraped:
                try:
                    if self._save_portal_expense_types(scraped, portal_url=portal_url) and on_status:
                        on_status(
                            f"Captured {len(scraped)} expense-type option(s) from your Oracle portal."
                        )
                except (OSError, ValueError) as exc:
                    from web.activity_log import activity_log
                    activity_log.emit("warning", f"Could not save Oracle expense types: {exc}")

    def _save_portal_expense_types(self, options: list[str], *, portal_url: str) -> bool:
        """Persist the portal's actual expense-type option labels to settings.

        These become the source of truth for classification and Step 3
        matching (``portal_expense_types`` in settings.json).  Returns True
        when the stored list actually changed.
        """
        cleaned = _clean_expense_type_options(options)
        if not cleaned:
            return False
        with self._settings_lock:
            raw = self._load_settings_raw()
            if raw.get("legacy_url") != portal_url or raw.get("portal_expense_types") == cleaned:
                return False
            raw["portal_expense_types"] = cleaned
            atomic_write_json(self._settings_path(), raw)
            return True

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def _settings_path(self) -> Path:
        return self.app_dir / "settings.json"

    def shares_anonymous_usage(self) -> bool:
        return self._load_settings_raw().get("share_anonymous_usage") is True

    def _get_oracle_approver(self) -> str:
        return str(self._load_settings_raw().get("approver") or "").strip()

    def get_portal_expense_types(self) -> list[str]:
        return _clean_expense_type_options(self._load_settings_raw().get("portal_expense_types"))

    @staticmethod
    def _receipt_ai_preferences(raw: dict[str, Any]) -> ReceiptAIPreferences:
        mode = raw.get("receipt_mode", DEFAULT_RECEIPT_MODE)
        if mode not in ("openai", "local"):
            return ReceiptAIPreferences(None, True)
        return ReceiptAIPreferences(mode, raw.get("receipt_ai_prompt_skip_mode") != mode)

    def get_receipt_ai_preferences(self) -> ReceiptAIPreferences:
        return self._receipt_ai_preferences(self._load_settings_raw())

    def get_receipt_ai_config(self, *, mode: ReceiptMode | None = None) -> ReceiptAIConfig:
        raw = self._load_settings_raw()
        if mode is None:
            mode = self._receipt_ai_preferences(raw).default_mode
        if mode == "local":
            from local_qwen import LOCAL_MODEL_NAME

            return ReceiptAIConfig(LOCAL_MODEL_NAME, "", mode="local")
        if mode == "openai":
            return ReceiptAIConfig(self._get_openai_model(raw), self._get_openai_key())
        raise ValueError("Choose a valid receipt processing mode in Settings.")

    def get_settings(self) -> dict[str, Any]:
        """Return user-facing settings (secrets are masked)."""
        raw = self._load_settings_raw()
        ai_preferences = self._receipt_ai_preferences(raw)
        openai_key = self._get_openai_key()
        oracle_error = ""
        try:
            oracle = keychain_credentials.get_oracle_credentials()
        except RuntimeError as exc:
            oracle = {}
            oracle_error = str(exc)
        settings = {
            "oracle_url": raw.get("legacy_url", ""),
            "approver": raw.get("approver", ""),
            "openai_model": self._get_openai_model(raw),
            "openai_key_set": bool(openai_key),
            "openai_key_hint": f"...{openai_key[-4:]}" if len(openai_key) >= 4 else "",
            "receipt_mode": ai_preferences.default_mode,
            "receipt_ai_ask_every_time": ai_preferences.ask_every_time,
            "portal_expense_types": _clean_expense_type_options(raw.get("portal_expense_types")),
            "nav_menu_label": raw.get("nav_menu_label", ""),
            "oracle_username": oracle.get("username", ""),
            "oracle_login_saved": bool(oracle.get("password")),
            "oracle_login_rejected": oracle.get("rejected") == "true",
            "oracle_login_error": oracle_error,
        }
        return settings

    def credentials_ready(self) -> bool:
        """True when required Oracle setup is complete, regardless of AI readiness."""
        return not self.missing_credentials()

    def missing_credentials(self) -> list[str]:
        """Return required Oracle settings that are still missing."""
        raw = self._load_settings_raw()
        missing: list[str] = []
        if not str(raw.get("legacy_url") or "").strip():
            missing.append("Oracle Portal URL")
        if not str(raw.get("approver") or "").strip():
            missing.append("Oracle approver display name")
        return missing

    def save_settings(
        self,
        oracle_url: str | None = None,
        approver: str | None = None,
        openai_key: str | None = None,
        openai_model: str | None = None,
        nav_menu_label: str | None = None,
        oracle_username: str | None = None,
        oracle_password: str | None = None,
        *,
        receipt_mode: ReceiptMode | None = None,
        receipt_ai_ask_every_time: bool | None = None,
        portal_expense_types: list[str] | None = None,
        share_anonymous_usage: bool | None = None,
    ) -> list[str]:
        """Persist settings. Returns list of warnings (empty = all good)."""
        if receipt_mode is not None and receipt_mode not in ("openai", "local"):
            return ["Choose a valid receipt processing mode."]
        if receipt_ai_ask_every_time is False and receipt_mode is None:
            return ["Choose a default receipt AI provider before turning off the prompt."]
        warnings: list[str] = []
        if oracle_username is not None and (oracle_username.strip() or oracle_password):
            try:
                error = keychain_credentials.save_oracle_credentials(
                    oracle_url if oracle_url is not None else self._load_settings_raw().get("legacy_url", ""),
                    oracle_username, oracle_password,
                )
                if error:
                    warnings.append(error)
            except (ValueError, RuntimeError) as exc:
                warnings.append(str(exc))

        with self._settings_lock:
            raw = self._load_settings_raw()
            if oracle_url is not None:
                if oracle_url.strip() != raw.get("legacy_url", ""):
                    previous = _clean_expense_type_options(raw.pop("portal_expense_types", None))
                    if previous and previous == _clean_expense_type_options(portal_expense_types):
                        portal_expense_types = None
                        warnings.append("Oracle portal changed. Add its expense types before categorizing charges.")
                raw["legacy_url"] = oracle_url.strip()
            if approver is not None:
                raw["approver"] = approver.strip()
            if openai_model is not None:
                raw["openai_model"] = openai_model.strip()
            if receipt_mode is not None:
                if receipt_mode != self._receipt_ai_preferences(raw).default_mode:
                    raw.pop("receipt_ai_prompt_skip_mode", None)
                raw["receipt_mode"] = receipt_mode
            if receipt_ai_ask_every_time is True:
                raw.pop("receipt_ai_prompt_skip_mode", None)
            elif receipt_ai_ask_every_time is False:
                raw["receipt_ai_prompt_skip_mode"] = receipt_mode
            if portal_expense_types is not None:
                raw["portal_expense_types"] = _clean_expense_type_options(portal_expense_types)
            if nav_menu_label is not None:
                raw["nav_menu_label"] = nav_menu_label.strip()
            if share_anonymous_usage is not None:
                raw["share_anonymous_usage"] = share_anonymous_usage
            raw.pop("expense_username", None)
            raw.pop("expense_portal_password", None)
            raw.pop("receipt_ai_provider", None)
            raw.pop("generate_rich_descriptions", None)
            atomic_write_json(self._settings_path(), raw)

        if openai_key is not None and openai_key.strip():
            w = self._set_openai_key(openai_key.strip())
            if w:
                warnings.append(w)
            os.environ["OPENAI_API_KEY"] = openai_key.strip()

        if openai_model and openai_model.strip():
            os.environ["OPENAI_MODEL"] = openai_model.strip()

        return warnings

    def clear_openai_key(self) -> str | None:
        """Remove the saved key and stop using the environment fallback."""
        with self._settings_lock:
            try:
                raw = self._load_settings_raw(strict=True)
            except (OSError, ValueError):
                return "Could not read the settings file. The saved OpenAI API key was not cleared."
            if error := keychain_credentials.delete_keychain_openai_key():
                return error

            raw.pop("openai_api_key", None)
            raw["ignore_openai_env_key"] = True
            try:
                atomic_write_json(self._settings_path(), raw)
            except OSError:
                return "Could not finish clearing the OpenAI API key because the settings file could not be updated."
            os.environ.pop("OPENAI_API_KEY", None)
        return None

    def _load_settings_raw(self, *, strict: bool = False) -> dict[str, Any]:
        try:
            raw = json.loads(self._settings_path().read_text(encoding="utf-8"))
            if strict and not isinstance(raw, dict):
                raise ValueError("Invalid settings file")
            return raw
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            if strict:
                raise
            return {}

    def _get_openai_key(self) -> str:
        try:
            val = keychain_credentials.get_keychain_openai_key()
            if val:
                return val.strip()
        except Exception:
            pass
        raw = self._load_settings_raw()
        if raw.get("openai_api_key"):
            return str(raw["openai_api_key"]).strip()
        if raw.get("ignore_openai_env_key") is True:
            return ""
        return os.environ.get("OPENAI_API_KEY", "") or ""

    def _get_openai_model(self, raw: dict[str, Any]) -> str:
        return raw.get("openai_model") or os.environ.get("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL

    def _set_openai_key(self, key: str) -> str | None:
        err = keychain_credentials.set_keychain_openai_key(key)
        if err is None:
            return None
        with self._settings_lock:
            raw = self._load_settings_raw()
            raw["openai_api_key"] = key
            atomic_write_json(self._settings_path(), raw)
        return f"Saved to settings file (keychain unavailable: {err})"

    # ------------------------------------------------------------------
    # Factory reset
    # ------------------------------------------------------------------

    def reset_all_data(self) -> None:
        """Delete all user data, caches, settings, and keychain entries.

        Wipes ``~/.expense-automator/`` back to an empty state and clears
        keychain credentials so the app behaves as a fresh install.
        """
        # Clear keychain secrets
        oracle_error = keychain_credentials.delete_oracle_credentials()
        if oracle_error:
            raise RuntimeError(oracle_error)
        ai_error = keychain_credentials.clear_keychain_ai_keys()
        if ai_error:
            raise RuntimeError(ai_error)

        # Remove every file and subdirectory inside app_dir
        if self.app_dir.is_dir():
            for child in list(self.app_dir.iterdir()):
                try:
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                except Exception:
                    pass
