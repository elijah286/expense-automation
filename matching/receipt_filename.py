"""Local hints from descriptive receipt names. Never infer an amount or currency."""
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
import re

_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})([-_.]?)(\d{2})\2(\d{2})(?!\d)")
_PRICE = re.compile(r"(?:^|[ _-])(?:[A-Z]{3}|[$€£¥])?\d+[.,]\d{2}(?:[A-Z]{3})?(?=$|[ _-])", re.I)
_CAMERA = re.compile(r"^(?:img|dscf?|pxl|photo|scan|screenshot|screen[ _-]?shot|capture|image|camera)\b", re.I)
_PLACEHOLDERS = {"", "unknown", "unknown vendor", "null", "none", "n/a"}


def missing_seller(value: object) -> bool:
    return str(value or "").strip().casefold() in _PLACEHOLDERS


@lru_cache(maxsize=1024)
def _parse(name: str) -> tuple[str, str]:
    stem = Path(name).stem
    stamps = list(_DATE.finditer(stem))
    if len(stamps) != 1:
        return "", ""
    stamp, = stamps
    try:
        day = date(int(stamp[1]), int(stamp[3]), int(stamp[4]))
    except ValueError:
        return "", ""
    # Keep only the descriptive part. Import suffixes and prices are never evidence.
    label = _PRICE.sub(" ", _DATE.sub(" ", stem))
    label = re.sub(r"(?:[_ ]\d+|\s*\(\d+\))$", "", label)
    label = " ".join(re.sub(r"[_-]+", " ", label).split())
    if missing_seller(label) or label.casefold() in {"receipt", "invoice", "statement", "order", "payment", "document", "copy"}:
        return "", ""
    if _CAMERA.match(label) or len(label) > 100 or not any(c.isalpha() for c in label):
        return "", ""
    return day.isoformat(), label


def filename_fields(scan: dict, source: object) -> dict[str, str]:
    """Keep hints separate from the document so approvals and edits retain their meaning."""
    if not source or scan.get("total_amount") is None or any(scan.get(key) for key in (
        "incomplete_pages", "transaction_canceled", "currency_conflict", "currency_unrecognized",
        "total_amount_conflict", "card_charge_conflict", "vendor_conflict", "equal_payment_hint", "date_conflict",
    )):
        return {}
    day, label = _parse(str(source).replace("\\", "/").rsplit("/", 1)[-1])
    if not day or (date.fromisoformat(day) - datetime.now(timezone.utc).date()).days > 1:
        return {}
    if scan.get("vendor_edited") and missing_seller(scan.get("vendor")):
        return {}
    saved = scan.get("receipt_date") or scan.get("transaction_date")
    if saved:
        if saved != day:
            return {}
        return {"filename_vendor": label}
    if scan.get("date_edited") or scan.get("date_month_day") or scan.get("date_basis"):
        return {}
    # An elapsed-time caption may be all the document provides. Never subtract
    # it from today's date, the download time or the photo creation time.
    literal = str(scan.get("printed_date") or "").strip()
    relative = re.fullmatch(r"(?:\d+\s+(?:hours?|days?|weeks?|months?)\s+ago|today|yesterday)", literal, re.I)
    if literal and not relative:
        return {}
    if scan.get("date_source") not in (None, "", "unresolved") and not (
        relative and scan["date_source"] == "ambiguous"
    ):
        return {}
    return {"filename_date": day, "filename_vendor": label}
