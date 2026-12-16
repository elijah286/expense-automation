from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from datetime import date
from difflib import SequenceMatcher
from functools import lru_cache
import re
from typing import Any
import unicodedata

from babel.numbers import get_currency_precision

from expense_match_normalize import parse_to_iso_date
from matching.assignment import Scores, assign_payments
from matching.money import parse_amount as _to_amount
from matching.receipt_filename import filename_fields, missing_seller
from matching.receipt_place import compatible_symbol, literal_currency
from matching.payments import is_paired_payment, payment_is_reserved, separate_card_payments, verified_pair_keys
from receipt_ai import receipt_scan_conflicts, recorded_trip_miles


DEFAULT_AMOUNT_TOLERANCE = 0.50
DEFAULT_DATE_WINDOW_DAYS = 3
MAX_PHOTO_DAYS_AFTER = 3
_MAX_REVIEW_RECEIPTS = 4


def _to_date(value: object) -> date | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        iso = parse_to_iso_date(s)
        return date.fromisoformat(iso) if iso else None


_BILLING_PREFIX = re.compile(r"^(?:(?:sq|tst|sp|card|paypal|pos)\s*\*+\s*|payment\s+)")
_SPACE_SEPARATED_PROCESSORS = {"sq", "tst"}
_COMPANY_SUFFIXES = {"inc", "llc", "ltd", "corp", "plc", "gmbh"}
_GENERIC_MERCHANTS = {"cafe", "hotel", "market", "parking", "paypal", "restaurant", "square", "store", "unknown"}
_GENERIC_MERCHANT_WORDS = _GENERIC_MERCHANTS | {
    "airport", "company", "coffee", "downtown", "food", "gas", "group", "international",
    "services", "station", "terminal", "the", "travel", "airlines", "airways", "transport",
    "accommodation", "payments", "retail", "rental", "management", "corporation", "logistics",
}


def _name_words(value: object) -> list[str]:
    text = unicodedata.normalize("NFKD", str(value or "").strip().casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.findall(r"[^\W_]+", _BILLING_PREFIX.sub("", text))


def seller_identity(value: object) -> str:
    """Compare scanned sellers across originals or pages, retaining branch numbers."""
    tokens = _name_words(value)
    while len(tokens) > 1 and tokens[-1] in _COMPANY_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def _merchant_tokens(value: object) -> list[str]:
    if missing_seller(value):
        return []
    tokens = _name_words(value)
    while tokens and (tokens[-1].isdigit() or tokens[-1] in _COMPANY_SUFFIXES):
        tokens.pop()
    return tokens


def _merchant_key(tokens: list[str]) -> str:
    key = "".join(tokens)
    return key if key not in _GENERIC_MERCHANTS and any(char.isalpha() for char in key) else ""


def _distinctive_word(word: str) -> bool:
    return len(word) >= 4 and word.isalpha() and word not in _GENERIC_MERCHANT_WORDS


def _has_distinctive_word(tokens: list[str]) -> bool:
    return any(map(_distinctive_word, tokens))


def _merchant_variant(first: list[str], second: list[str]) -> bool:
    short, long = sorted((first, second), key=len)
    return (
        2 <= len(short) < len(long)
        and long[:len(short)] == short
        and _has_distinctive_word(short)
    )


def _descriptor_words(tokens: list[str]) -> list[str]:
    if tokens and tokens[0] in _SPACE_SEPARATED_PROCESSORS and _has_distinctive_word(tokens[1:]):
        return tokens[1:]
    return tokens


def classification_seller(value: object) -> str:
    """Require the same distinctive name and branch after payment processor prefixes."""
    tokens = _descriptor_words(seller_identity(value).split())
    return " ".join(tokens) if not missing_seller(value) and _has_distinctive_word(tokens) else ""


def _abbreviated_descriptor(raw: str, words: list[str], seller: list[str]) -> bool:
    """Accept bounded statement truncation or omitted intermediate words, never fuzzy spelling alone."""
    if not words or not seller:
        return False
    first = words[0]
    if len(words) == 1:
        # A trailing payment reference can consume most of the billing field.
        return bool(
            re.search(r"[\s#*-]\d{6,}$", raw.strip()) and len(first) >= 6
            and _distinctive_word(first) and _distinctive_word(seller[0])
            and seller[0].startswith(first) and len(first) >= 0.8 * len(seller[0])
            and all(word in _GENERIC_MERCHANT_WORDS for word in seller[1:])
        )
    if len(words) == len(seller) + 1 and len(first) <= 3 and len(seller) >= 3:
        words = words[1:]
    if not _distinctive_word(words[0]) or words[0] != seller[0]:
        return False
    # Require ordered agreement on the rest of the descriptor, including
    # branch words. A clipped final word needs two preceding matches.
    if len(words) >= 3 and words[:-1] == seller[:-1] and len(words[-1]) >= 4:
        return seller[-1].startswith(words[-1]) and len(words[-1]) >= len(seller[-1]) / 2
    if not any(_distinctive_word(token) for token in words[1:]) or len(words) >= len(seller):
        return False
    remaining = iter(seller[1:])
    return all(word in remaining for word in words[1:])


@lru_cache(maxsize=4096)
def merchant_name_similarity(merchant: str, vendor: str) -> float:
    """Rank spelling and branch variants for re-checks, not as proof of identity."""
    first = _descriptor_words(_merchant_tokens(merchant[:160]))
    second = _descriptor_words(_merchant_tokens(vendor[:160]))
    brand = max(
        (SequenceMatcher(None, a, b, autojunk=False).ratio()
         for a in first if _distinctive_word(a) for b in second if _distinctive_word(b)),
        default=0.0,
    )
    if brand < 0.80:
        return 0.0
    name = SequenceMatcher(None, " ".join(first), " ".join(second), autojunk=False).ratio()
    return (brand + name) / 2


def _matching_store_prefix(descriptor: list[str], vendor: list[str]) -> bool:
    return len(descriptor) > 2 and descriptor[:2] == vendor[:2] and _has_distinctive_word(descriptor[:2])


def merchant_in_receipt_header(
    txn: dict[str, Any], receipt: dict[str, Any], text: str, *, check_cached_spelling: bool = False,
) -> bool:
    """Check complete descriptor words in the printed seller and location header."""
    merchant = txn.get("merchant_name") or txn.get("merchant")
    descriptor = _descriptor_words(_merchant_tokens(merchant))
    vendor = _merchant_tokens(receipt.get("vendor"))
    if len(descriptor) < 2 or not vendor or not _has_distinctive_word(descriptor):
        return False
    rows = []
    for row in text.splitlines()[:12]:
        if re.match(r"\s*(?:bill(?:ed)? to|ship(?:ped)? to|customer|cardholder)\b", row, re.IGNORECASE):
            break
        if row.strip():
            rows.append(_merchant_tokens(row))
    for i, row in enumerate(rows):
        if check_cached_spelling and i < 3 and row == descriptor:
            return True
        if row != vendor:
            continue
        if row == descriptor:
            return True
        if i + 1 < len(rows) and len(descriptor[0]) == 3 and row[-1] == descriptor[0]:
            # Terminal concessions print the location code and full outlet on adjacent lines.
            outlet = rows[i + 1]
            if len(outlet) >= 2 and _has_distinctive_word(outlet):
                if descriptor[1:] == outlet or (
                    2 <= len(descriptor[1]) <= 4 and descriptor[1].isalpha() and descriptor[2:] == outlet
                ):
                    return True
        # Square and Toast can use the branch label in place of the seller's suffix.
        if (
            re.match(r"\s*(?:sq|tst)\b", str(merchant), re.IGNORECASE)
            and len(descriptor) == 3 and _matching_store_prefix(descriptor, row)
            and descriptor[2] not in _GENERIC_MERCHANT_WORDS
            and any(branch[:1] == descriptor[2:] and len(branch) > 1 for branch in rows[i + 1:i + 3])
        ):
            return True
    return False


def shared_brand(descriptor: object, vendor: object, proposed: object) -> bool:
    """A model cannot invent its supporting name or cite a generic terminal or store."""
    if not isinstance(proposed, str) or len(proposed) > 80:
        return False
    words = _merchant_tokens(proposed)
    return bool(words and _has_distinctive_word(words)
                and set(words) <= set(_merchant_tokens(descriptor)) & set(_merchant_tokens(vendor)))


def _alias_key(descriptor: object, location: object) -> str:
    key = _merchant_key(_merchant_tokens(descriptor))
    if not key:
        return ""
    # Keep concessions and store numbers local to the observed branch.
    from matching.location import merchant_place
    place = merchant_place(location)
    scope = [place.get(field, "").casefold() for field in ("country", "region", "city", "venue")]
    branch = re.search(r"(?:#|\s)(\d{2,})\s*$", str(descriptor))
    if branch or any(scope):
        return "|".join([key, branch[1] if branch else "", *scope])
    return key


def approved_merchant_aliases(
    transactions: list[dict[str, Any]],
    receipts: list[dict[str, Any]],
    approved: dict[str, dict[str, Any]],
    *,
    history: Iterable[dict[str, Any]] = (),
) -> dict[str, str]:
    merchants = {
        str(txn.get("line_id") or "").strip(): _alias_key(txn.get("merchant_name") or txn.get("merchant"), txn.get("merchant_location"))
        for txn in transactions if not txn.get("manual_kind")
    }
    vendors = {
        str(receipt.get("source_file") or "").strip(): _merchant_key(_merchant_tokens(receipt.get("vendor")))
        for receipt in receipts
    }
    seen: dict[str, set[str]] = {}
    for line_id, match in approved.items():
        merchant = merchants.get(line_id)
        vendor = vendors.get(str(match.get("source_file") or "").strip())
        # Confirming that one ledger covers two charges does not establish a seller alias.
        if is_paired_payment(match):
            continue
        if match.get("approved") and merchant and vendor:
            seen.setdefault(merchant, set()).add(vendor)

    for report in history:
        # Recovered records can bind old approvals to reused line IDs.
        if report.get("recovered"):
            continue
        archived_vendors = {
            receipt["source_file"]: _merchant_key(_merchant_tokens(analysis.get("vendor")))
            for receipt in report.get("receipts", [])
            if isinstance(receipt, dict) and isinstance(receipt.get("source_file"), str)
            and isinstance(analysis := receipt.get("analysis"), dict)
        }
        for expense in report.get("expenses", []):
            if not isinstance(expense, dict) or expense.get("kind") != "credit_card":
                continue
            approval = expense.get("approval")
            if not isinstance(approval, dict) or approval.get("approved") is not True:
                continue
            if is_paired_payment(approval):
                continue
            path = approval.get("source_file")
            merchant = _alias_key(expense.get("merchant"), expense.get("merchant_location"))
            vendor = archived_vendors.get(path) if isinstance(path, str) else None
            if merchant and vendor:
                seen.setdefault(merchant, set()).add(vendor)
    return {merchant: next(iter(known)) for merchant, known in seen.items() if len(known) == 1}


def _confidence_level(c: float) -> str:
    if c >= 0.85:
        return "high"
    if c >= 0.60:
        return "medium"
    return "low"


_TIP_RE = re.compile(r"tip|gratuit", re.IGNORECASE)


def _is_tip_item(desc: object) -> bool:
    return bool(_TIP_RE.search(str(desc or "")))


def _currency(value: object) -> str:
    code = str(value or "").strip().upper()
    return "CNY" if code == "RMB" else code


def _item_payment(item: object, native_currency: str) -> tuple[float | None, str, bool]:
    if not isinstance(item, dict):
        return None, "", False
    return (
        _to_amount(item.get("amount")),
        _currency(item.get("currency")) or native_currency,
        _is_tip_item(item.get("description")),
    )


_COPY_EVIDENCE_FIELDS = (
    "receipt_date", "transaction_date", "currency", "matched_amount", "total_amount",
    "subtotal", "card_charged_amount", "card_charged_currency", "explicit_card_charge",
    "card_charge_conflict", "merchant_location", "photo_taken_date", "currency_inferred", "total_reconciled",
    "transaction_canceled", "date_month_day", "date_basis", "total_from_closeup", "equal_payment_hint", "verified_pair",
    "trip_miles",
)


def _receipt_copy_evidence(receipt: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    evidence = {field: receipt.get(field) for field in _COPY_EVIDENCE_FIELDS}
    native = _currency(receipt.get("currency"))
    items = receipt.get("line_items")
    payments = Counter(_item_payment(item, native) for item in items) if isinstance(items, list) else Counter()
    evidence.update(vendor=_merchant_tokens(receipt.get("vendor")), line_items=payments)
    evidence["card_payments"] = tuple(payment.key for payment in separate_card_payments(receipt))
    for field in ("tip_amount", "pre_tip_amount"):
        evidence[field] = _to_amount(receipt.get(field))

    if (
        not native or _currency(receipt.get("card_charged_currency")) != native
        or receipt.get("explicit_card_charge") or receipt.get("card_charge_conflict")
    ):
        return evidence, False
    total = _to_amount(receipt.get("total_amount"))
    subtotal = _to_amount(receipt.get("subtotal"))
    tax = _to_amount(receipt.get("tax"))
    charge = _to_amount(receipt.get("card_charged_amount"))
    tips = [amount for amount, currency, is_tip in payments.elements() if is_tip and currency == native]
    if (
        total is None or subtotal is None or tax is None or charge is None
        or subtotal <= 0 or tax < 0 or len(tips) != 1 or (tip := tips[0]) is None or tip <= 0
    ):
        return evidence, False
    before_tip = round(subtotal + tax, 6)
    if round(before_tip + tip, 6) != total or charge not in (before_tip, total):
        return evidence, False
    # Copies of a finalized receipt may report either the authorization or the total with tip.
    evidence["card_charged_amount"] = total
    return evidence, charge == before_tip


def representative_receipt_copy(scans: list[dict[str, Any]]) -> int | None:
    """Compare scans only after establishing that the rendered pixels are identical."""
    if not scans or any(
        r.get("card_charge_conflict") or r.get("currency_conflict") or r.get("total_amount_conflict")
        or (r.get("card_payments") and not separate_card_payments(r))
        for r in scans
    ):
        return None
    evidence = [_receipt_copy_evidence(scan) for scan in scans]
    if all(fields == evidence[0][0] for fields, _ in evidence[1:]):
        return next((i for i, (_, pre_tip) in enumerate(evidence) if not pre_tip), 0)
    if any(fields["trip_miles"] != evidence[0][0]["trip_miles"] for fields, _ in evidence[1:]):
        return None

    # The same photo can be scanned with different item descriptions, tax,
    # tip breakdown or venue spelling. Compare the actual settlement instead.
    # Never combine a date from one scan with an amount from another.
    currencies = {_currency(r.get("currency")) for r in scans} - {""}
    if len(currencies) != 1:
        return None
    identity = None
    eligible = []
    for i, (r, (fields, pre_tip)) in enumerate(zip(scans, evidence)):
        day = r.get("receipt_date") or r.get("transaction_date")
        total = _to_amount(r.get("total_amount"))
        if not fields["vendor"] or not day or total is None or fields["card_payments"]:
            return None
        if r.get("transaction_date") and r["transaction_date"] != day:
            return None
        if r.get("matched_amount") is not None and _to_amount(r["matched_amount"]) != total:
            return None
        key = (fields["vendor"], day, total, _to_amount(fields["card_charged_amount"]),
               _currency(fields["card_charged_currency"]), bool(fields["explicit_card_charge"]))
        if identity is not None and identity != key:
            return None
        identity = key
        if _currency(r.get("currency")):
            eligible.append((pre_tip, "card_payments" not in r, i))
    return min(eligible)[-1] if eligible else None


def _txn_currency(txn: dict[str, Any]) -> str:
    explicit = _currency(txn.get("currency"))
    amount = str(txn.get("amount") or "")
    tokens = {_currency(code) for code in re.findall(r"(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])", amount)}
    if explicit:
        tokens.add(explicit)
    return next(iter(tokens)) if len(tokens) == 1 else ""


def charge_printed_in_receipt(txn: dict[str, Any], text: str) -> bool:
    amount = _to_amount(txn.get("amount"), _txn_currency(txn))
    if amount is None or get_currency_precision(_txn_currency(txn)) != 2:
        return False
    whole, cents = f"{amount:.2f}".split(".")
    return bool(re.search(rf"(?<![\d.,(-]){re.escape(whole)}[.,]{cents}(?![\d.,])", text))


def has_card_payment_evidence(receipt: dict) -> bool:
    return any(receipt.get(field) for field in (
        "explicit_card_charge", "card_payments", "equal_payment_hint", "same_card_payment_total",
    ))


def mileage_evidence_agrees(txn: dict, receipt: dict) -> bool:
    """Check printed trip evidence, never the USD reimbursement estimate."""
    day = _to_date(txn.get("transaction_date"))
    miles = recorded_trip_miles(receipt.get("trip_miles"))
    return bool(
        day and miles is not None and day == _to_date(receipt.get("receipt_date"))
        and miles == txn.get("miles")
        and not (receipt.get("date_basis") or receipt.get("transaction_canceled")
                 or receipt_scan_conflicts(receipt) or has_card_payment_evidence(receipt))
    )


def _best_amount_delta(txn: dict[str, Any], receipt: dict[str, Any]) -> float | None:
    """Compare only stated amounts in the transaction's currency, not FX estimates."""
    t_cur = _txn_currency(txn)
    t_amt = _to_amount(txn.get("amount"), t_cur)
    if t_amt is None or not t_cur or receipt.get("card_charge_conflict") is True:
        return None
    deltas: list[float] = []

    nat_cur = _currency(receipt.get("currency"))
    if txn.get("manual_kind") == "cash":
        if nat_cur != t_cur or has_card_payment_evidence(receipt):
            return None
        native = _to_amount(receipt.get("total_amount"), nat_cur)
        if native is None:
            native = _to_amount(receipt.get("matched_amount"), nat_cur)
        return round(abs(t_amt - native), 6) if native is not None else None
    cc_cur = _currency(receipt.get("card_charged_currency"))
    cc_amt = _to_amount(receipt.get("card_charged_amount"), cc_cur)
    total = _to_amount(receipt.get("total_amount"), nat_cur)
    before_tip = _to_amount(receipt.get("pre_tip_amount"), nat_cur)
    if nat_cur == t_cur and before_tip == t_amt and before_tip != total:
        return None
    if cc_cur == nat_cur and cc_amt is not None and cc_amt != total:
        if receipt.get("explicit_card_charge") is not True or cc_amt == before_tip:
            cc_amt = None
    if receipt.get("explicit_card_charge") is True and cc_amt is not None and cc_cur:
        # A split tender or converted card settlement supersedes the native purchase total.
        return round(abs(t_amt - cc_amt), 6) if t_cur == cc_cur else None

    # Legacy scans can contain merchandise, tax or a tip. Only validated
    # separate_card_payments() can make a component a standalone charge.
    if nat_cur == t_cur:
        native = total if total is not None else _to_amount(receipt.get("matched_amount"), nat_cur)
        if native is not None:
            deltas.append(abs(t_amt - native))

    if cc_amt is not None and cc_cur == t_cur:
        deltas.append(abs(t_amt - cc_amt))

    return round(min(deltas), 6) if deltas else None


@dataclass(frozen=True)
class ReceiptMatchEvidence:
    amount_delta: float | None
    date_gap: int | None
    merchant_matches: bool
    merchant_variant: bool = False
    merchant_prefix_matches: bool = False
    separate_payments: bool = False
    receipt_payment: str = ""
    photo_days_after: int | None = None
    needs_confirmation: bool = False
    filename_reason: str = ""

    @property
    def exact_amount(self) -> bool:
        if self.separate_payments:
            return bool(self.receipt_payment)
        return self.amount_delta == 0


def _filename_match(
    txn: dict, receipt: dict, descriptor: list[str], seller_agrees: bool,
    transaction_day: date, delta: float | None, known_vendor: str | None,
) -> str:
    """Only use a filename for a corroborated charge on the same calendar day."""
    if delta not in (None, 0) or not descriptor or receipt.get("card_payments") or receipt.get("explicit_card_charge"):
        return ""
    hints = filename_fields(receipt, receipt.get("source_file"))
    if not hints or (hints.get("filename_date") or receipt.get("receipt_date")
                     or receipt.get("transaction_date")) != transaction_day.isoformat():
        return ""
    words = _merchant_tokens(hints["filename_vendor"])
    if not _has_distinctive_word(words):
        return ""
    # Card descriptions can compress quantity and product into one word.
    billed = "".join(re.sub(r"^\d{1,3}x(?=[^\W\d_]|$)", "", word) for word in descriptor)
    named = "".join(words)
    scanned = _merchant_tokens(receipt.get("vendor"))
    seller = "".join(scanned)
    # A filename may name the seller while the scan names the product.
    # Require agreement on the full descriptor, including any branch words.
    if named != billed and not (
        named == descriptor[0] and (seller_agrees or (named + seller == billed and _has_distinctive_word(scanned)))
    ):
        return ""

    def named_component(key: str) -> bool:
        return any(key == "".join(words[:i]) or key == "".join(words[-i:]) for i in range(1, len(words) + 1))

    if not seller_agrees:
        if known_vendor and not named_component(known_vendor):
            return ""
        if not missing_seller(receipt.get("vendor")) and (
            receipt.get("vendor_edited") or not _has_distinctive_word(scanned)
            or (named == billed and not named_component(seller))
        ):
            return ""
    unit = _txn_currency(txn)
    amount = _to_amount(txn.get("amount"), unit)
    if (not literal_currency(unit) or amount is None or amount <= 0
            or _to_amount(receipt.get("total_amount"), unit) != amount
            or (receipt.get("currency") and _currency(receipt["currency"]) != unit)):
        return ""
    if delta is None:
        # A compatible symbol can support this pair. It does not establish
        # the receipt's ISO currency for any other transaction.
        if (receipt.get("currency") or receipt.get("card_charged_amount") is not None
                or not receipt.get("currency_symbol") or not compatible_symbol(receipt["currency_symbol"], unit)
                or _best_amount_delta(txn, {**receipt, "currency": unit}) != 0):
            return ""
    detail = "seller and date" if hints.get("filename_date") else "seller"
    reason = f"The printed total agrees. The filename supports the {detail}."
    if delta is None:
        reason += f" Check that the printed symbol means {unit}."
    return reason


def receipt_match_evidence(
    txn: dict[str, Any], receipt: dict[str, Any], merchant_aliases: Mapping[str, str] | None = None,
) -> ReceiptMatchEvidence:
    merchant_tokens = _merchant_tokens(txn.get("merchant_name") or txn.get("merchant"))
    vendor_tokens = _merchant_tokens(receipt.get("vendor"))
    merchant = _merchant_key(merchant_tokens)
    vendor = _merchant_key(vendor_tokens)
    descriptor = _descriptor_words(merchant_tokens)
    known_vendor = merchant_aliases.get(_alias_key(
        txn.get("merchant_name") or txn.get("merchant"), txn.get("merchant_location")
    )) if merchant_aliases else None
    same = bool(vendor and (vendor == merchant or vendor == known_vendor))
    variant = bool(merchant and vendor and not same and _merchant_variant(merchant_tokens, vendor_tokens))
    if merchant and vendor and not same and not known_vendor:
        variant = variant or _abbreviated_descriptor(
            str(txn.get("merchant_name") or txn.get("merchant") or ""), descriptor, vendor_tokens,
        )
    if merchant and vendor and not same and descriptor != merchant_tokens:
        # Some Oracle card descriptors lose the asterisk after the processor code.
        variant = variant or vendor == _merchant_key(descriptor) or _merchant_variant(descriptor, vendor_tokens)
    if receipt.get("vendor_conflict"):
        same = variant = False
    t_date = _to_date(txn.get("transaction_date") or txn.get("date"))
    r_date = _to_date(receipt.get("receipt_date") or receipt.get("transaction_date"))
    photo_days_after = None
    if t_date and r_date is None and isinstance(capture_day := receipt.get("photo_taken_date"), str):
        try:
            gap = (date.fromisoformat(capture_day) - t_date).days
        except ValueError:
            pass
        else:
            if 0 <= gap <= MAX_PHOTO_DAYS_AFTER:
                photo_days_after = gap
    payments = separate_card_payments(receipt)
    payment_key = ""
    if (
        receipt.get("incomplete_pages") or receipt.get("card_charge_conflict")
        or receipt.get("total_amount_conflict") or receipt.get("currency_conflict")
        or (receipt.get("card_payments") and not payments)
    ):
        delta = None
    elif payments and not txn.get("manual_kind"):
        currency = _txn_currency(txn)
        amount = _to_amount(txn.get("amount"), currency)
        options = [
            (round(abs(float(p.amount) - amount), 6), p.key)
            for p in payments if amount is not None and p.currency == currency
        ]
        delta, closest = min(options, default=(None, ""))
        # Two equal settlements have separate identities, but price cannot tell them apart.
        if delta == 0 and sum(diff == 0 for diff, _ in options) == 1:
            payment_key = closest
    else:
        delta = _best_amount_delta(txn, receipt)
    if (not txn.get("manual_kind") and t_date and (not r_date or not (same or variant) or delta is None)
            and (reason := _filename_match(txn, receipt, descriptor, same or variant, t_date, delta, known_vendor))):
        return ReceiptMatchEvidence(
            amount_delta=0, date_gap=0, merchant_matches=True, merchant_variant=True,
            needs_confirmation=True, filename_reason=reason,
        )
    return ReceiptMatchEvidence(
        amount_delta=delta,
        date_gap=abs((t_date - r_date).days) if t_date and r_date else None,
        merchant_matches=same or variant,
        merchant_variant=variant or bool(receipt.get("vendor_from_header")),
        merchant_prefix_matches=_matching_store_prefix(descriptor, vendor_tokens),
        separate_payments=bool(payments),
        receipt_payment=payment_key,
        photo_days_after=photo_days_after,
        needs_confirmation=bool(receipt.get("currency_inferred") or receipt.get("total_reconciled")
                                or receipt.get("transaction_canceled") or receipt.get("total_from_closeup")
                                or receipt.get("date_source") == "transcription_unverified"),
    )


def available_equal_payment(
    txn: dict, receipt: dict, reservations: Mapping[str, Set[str]], path: str,
) -> str:
    """Only an explicit manual match may reserve one of several equal settlements."""
    if txn.get("manual_kind"):
        return ""
    code = _txn_currency(txn)
    amount = _to_amount(txn.get("amount"), code)
    if keys := verified_pair_keys(receipt):
        hint = receipt["equal_payment_hint"]
        if code != hint["currency"] or amount != hint["amount"]:
            return ""
        return next((key for key in keys if not payment_is_reserved(reservations, path, key)), "")
    return next((p.key for p in separate_card_payments(receipt)
                 if p.repeated_amount and p.currency == code and float(p.amount) == amount
                 and not payment_is_reserved(reservations, path, p.key)), "")


def amounts_indistinguishable(first: dict[str, Any], second: dict[str, Any]) -> bool:
    currency = _txn_currency(first)
    if not currency or currency != _txn_currency(second):
        return False
    amount, other = _to_amount(first.get("amount"), currency), _to_amount(second.get("amount"), currency)
    return amount is not None and other is not None and round(abs(amount - other), 6) <= 0.05


def _equal_charge_lines(
    transactions: list[dict], scan: dict, window: int, unit: str, amount: float | None, *,
    allow_single: bool = False, remaining_payment: bool = False,
) -> list[int]:
    if (scan.get("transaction_canceled") or not unit or not amount or amount <= 0
            or round(2 * amount, 6) != _to_amount(scan.get("total_amount"), unit)):
        return []
    if _currency(scan.get("currency")) not in ("", unit):
        return []
    settlement_day = _to_date(scan["verified_pair"]["date"]) if verified_pair_keys(scan) else None
    members = []
    for i, txn in enumerate(transactions):
        if (txn.get("manual_kind") or txn.get("line_id") in scan.get("_rejected_lines", ()) or _txn_currency(txn) != unit
                or _to_amount(txn.get("amount"), unit) != amount):
            continue
        if settlement_day:
            if _to_date(txn.get("transaction_date")) == settlement_day:
                members.append(i)
            continue
        evidence = receipt_match_evidence(txn, scan)
        if (evidence.date_gap is not None and evidence.date_gap <= window) or evidence.photo_days_after is not None:
            members.append(i)
    if (allow_single and sum(not txn.get("manual_kind") for txn in transactions) == 1) or (
        remaining_payment and len(members) == 1
    ):
        return members
    if len(members) != 2:
        return []
    merchants = {_merchant_key(_merchant_tokens(transactions[i].get("merchant_name"))) for i in members}
    return members if len(merchants) == 1 and "" not in merchants else []


def should_recheck_split(transactions: list[dict], scan: dict) -> bool:
    """Only queue a reread. Arithmetic on its own is never payment evidence."""
    if any(scan.get(k) for k in (
        "card_payments", "explicit_card_charge", "incomplete_pages",
        "currency_conflict", "total_amount_conflict", "card_charge_conflict",
    )):
        return False
    if scan.get("equal_payment_hint") and "verified_pair" in scan:
        return False
    unit = _currency(scan.get("currency"))
    total = _to_amount(scan.get("total_amount"), unit)
    return bool(total and _equal_charge_lines(
        transactions, scan, DEFAULT_DATE_WINDOW_DAYS, unit, total / 2,
        allow_single=scan.get("date_basis") in ("hotel_bill", "hotel_checkout"),
    ))


def _possible_split_groups(
    transactions: list[dict], receipts: list[dict], aliases: Mapping[str, str] | None,
    reservations: Mapping[str, Set[str]] | None, window: int, *, allow_single: bool = False,
) -> dict[int, list[str]]:
    """A possible split justifies review only, never inferred settlement identities."""
    groups: dict[int, list[str]] = {}
    for scan in receipts:
        path = str(scan.get("source_file") or scan.get("receipt_id") or "").strip()
        used = (reservations or {}).get(path)
        partial = bool(used and used < set(verified_pair_keys(scan)))
        if not path or (used and not partial) or any(scan.get(k) for k in (
            "card_payments", "explicit_card_charge", "card_charge_conflict", "total_amount_conflict", "currency_conflict",
        )):
            continue
        if isinstance(hint := scan.get("equal_payment_hint"), dict) and not scan.get("incomplete_pages"):
            unit = _currency(hint.get("currency"))
            for idx in _equal_charge_lines(
                transactions, scan, window, unit, _to_amount(hint.get("amount"), unit),
                allow_single=allow_single, remaining_payment=partial,
            ):
                groups.setdefault(idx, []).append(path)
            continue
        code = _currency(scan.get("currency"))
        tip = _to_amount(scan.get("tip_amount"), code)
        base = _to_amount(scan.get("pre_tip_amount"), code)
        total = _to_amount(scan.get("total_amount"), code)
        if not code or not tip or not base or tip <= 0 or base <= tip or round(base + tip, 6) != total:
            continue
        members = {tip: [], base: [], total: []}
        for i, txn in enumerate(transactions):
            if txn.get("manual_kind") or txn.get("line_id") in scan.get("_rejected_lines", ()) or _txn_currency(txn) != code:
                continue
            amount = _to_amount(txn.get("amount"), code)
            if amount not in members:
                continue
            evidence = receipt_match_evidence(txn, scan, aliases)
            if evidence.merchant_matches and evidence.date_gap is not None and evidence.date_gap <= window:
                members[amount].append(i)
        if not members[total] and len(members[tip]) == len(members[base]) == 1:
            for idx in (members[base][0], members[tip][0]):
                groups.setdefault(idx, []).append(path)
    return groups


def _payment_view(
    receipt: dict, transactions: list[dict], reservations: Mapping[str, Set[str]] | None, window: int,
    aliases: Mapping[str, str] | None,
) -> dict:
    """Allow one posted total only for reconciled payments on the same card and day."""
    if not receipt.get("same_card_payment_total") or not separate_card_payments(receipt):
        return receipt
    path = receipt.get("source_file") or receipt.get("receipt_id")
    if reservations and reservations.get(path):
        return receipt
    # A component charge takes precedence over a combined posting. Never offer
    # both representations for assignment, or reserve a payment more than once.
    for line in transactions:
        if line.get("line_id") in receipt.get("_rejected_lines", ()):
            continue
        evidence = receipt_match_evidence(line, receipt, aliases)
        if (evidence.merchant_matches and evidence.amount_delta == 0
                and evidence.date_gap is not None and evidence.date_gap <= window):
            return receipt
    return {**receipt, "card_payments": []}


def match_transactions_to_receipts(
    transactions: list[dict[str, Any]],
    receipts: list[dict[str, Any]],
    *,
    amount_tolerance: float = DEFAULT_AMOUNT_TOLERANCE,
    date_window_days: int = DEFAULT_DATE_WINDOW_DAYS,
    merchant_aliases: Mapping[str, str] | None = None,
    reservations: Mapping[str, Set[str]] | None = None,
) -> list[dict[str, Any]]:
    """
    Deterministic first-pass matcher:
    Require a stated amount, compatible currency, agreeing merchant, and nearby date.
    Pick one eligible original per charge while protecting competing card lines.
    """
    # Phase 1: build scored candidates for every (txn, receipt) pair.
    receipts = [_payment_view(r, transactions, reservations, date_window_days, merchant_aliases) for r in receipts]
    candidates: Scores = {}
    confirmation: dict[tuple[int, str], str] = {}
    txn_ids: list[str] = []
    review_paths: dict[int, list[str]] = {}

    for ti, txn in enumerate(transactions):
        txn_id = str(txn.get("line_id") or txn.get("transaction_id") or "").strip()
        txn_ids.append(txn_id)
        if txn.get("manual_kind") == "mileage":
            review_paths[ti] = list(dict.fromkeys(
                path for receipt in receipts
                if mileage_evidence_agrees(txn, receipt) and txn_id not in receipt.get("_rejected_lines", ())
                and (path := str(receipt.get("source_file") or receipt.get("receipt_id") or "").strip())
                and not payment_is_reserved(reservations or {}, path, "")
            ))[:_MAX_REVIEW_RECEIPTS]
            continue
        line_candidates: dict[tuple[str, str], tuple[float, bool]] = {}
        filename_paths = set()
        sellers = {}
        review_candidates: dict[str, tuple[bool, bool, int, int]] = {}
        amount_only: set[str] = set()
        for receipt in receipts:
            r_key = str(receipt.get("source_file") or receipt.get("receipt_id") or "").strip()
            if not r_key or txn_id in receipt.get("_rejected_lines", ()):
                continue
            if txn.get("manual_kind") == "cash" and has_card_payment_evidence(receipt):
                continue
            evidence = receipt_match_evidence(txn, receipt, merchant_aliases)
            payment = evidence.receipt_payment
            if reservations and payment_is_reserved(reservations, r_key, payment):
                continue
            delta, gap = evidence.amount_delta, evidence.date_gap
            near = gap is not None and gap <= date_window_days
            exact = evidence.exact_amount
            close = delta is not None and delta <= amount_tolerance
            if (exact and (near or evidence.photo_days_after is not None)) or (
                evidence.merchant_matches and ((near and (close or delta is None)) or (exact and gap is None))
            ):
                rank = (
                    not (evidence.merchant_matches and near), not exact,
                    gap if gap is not None else date_window_days + 1,
                    evidence.photo_days_after if evidence.photo_days_after is not None else MAX_PHOTO_DAYS_AFTER + 1,
                )
                review_candidates[r_key] = min(rank, review_candidates.get(r_key, rank))
            elif exact and gap is None:
                amount_only.add(r_key)

            # Near misses are review evidence only, even with the same merchant and date.
            if receipt.get("transaction_canceled") or not evidence.merchant_matches or gap is None or not (near and exact):
                continue
            date_score = 1.0 - gap / max(date_window_days, 1)
            score = 0.70 + 0.30 * date_score
            # Apply the uncertainty penalty before assignment so that a
            # confirmed charge beats an inferred one on the same day.
            if evidence.merchant_variant or evidence.needs_confirmation:
                score = 0.66 + 0.18 * date_score
                if evidence.merchant_variant and evidence.needs_confirmation:
                    score -= 0.02
            if evidence.filename_reason:
                filename_paths.add(r_key)
                score = 0.70 if receipt.get("currency") else 0.66
                confirmation[ti, r_key] = evidence.filename_reason
            elif evidence.needs_confirmation:
                confirmation[ti, r_key] = (
                    "Check the estimated year against the original." if receipt.get("date_month_day") else
                    "Confirm the date order suggested by the photo date." if receipt.get("date_basis") == "photo_order" else
                    "Check the currency inferred from printed locations." if receipt.get("currency_inferred") else
                    "Check the transcribed purchase date against the original." if receipt.get("date_source") == "transcription_unverified" else
                    "Check the total recovered from the close-up." if receipt.get("total_from_closeup") else
                    "Check the tipped total recovered from the printed amounts."
                )
            entry = (score, not evidence.merchant_variant)
            key = (r_key, payment)
            line_candidates[key] = max(entry, line_candidates.get(key, entry))
            sellers[key] = seller_identity(receipt.get("vendor"))
        review_paths[ti] = sorted(review_candidates, key=review_candidates.__getitem__)[:_MAX_REVIEW_RECEIPTS]
        if not review_paths[ti] and len(amount_only) == 1:
            review_paths[ti] = list(amount_only)
        if line_candidates:
            # Keep the filename fallback out of competition with eligible document evidence.
            printed = {key: value for key, value in line_candidates.items() if key[0] not in filename_paths}
            line_candidates = printed or line_candidates
            # Ambiguous abbreviations for different sellers are not duplicate photos.
            best = max(line_candidates.values())
            if not best[1] and len({sellers[k] for k, v in line_candidates.items() if best[0] - v[0] < .05}) > 1:
                continue
            candidates[ti] = line_candidates

    groups = _possible_split_groups(transactions, receipts, merchant_aliases, reservations, date_window_days)
    assigned = assign_payments(candidates)
    bidders = Counter(p for options in candidates.values() for p in options)
    equal_payments = {r.get("source_file") or r.get("receipt_id") for r in receipts if r.get("equal_payment_hint")}
    ambiguous = candidates.keys() - assigned.keys()

    # Phase 3: build output for every transaction.
    output: list[dict[str, Any]] = []
    for ti in range(len(transactions)):
        txn_id = txn_ids[ti]
        if transactions[ti].get("manual_kind") == "mileage":
            paths = review_paths[ti]
            output.append({
                "transaction_id": txn_id, "receipt_id": None, "confidence": 0.0,
                "confidence_level": "low", "review_receipts": paths,
                "reasoning": (
                    "Printed trip date and miles agree. Review the original before linking it."
                    if paths else "No available scanned receipt states the same trip date and miles."
                ),
            })
            continue
        if ti not in assigned:
            if ti in groups:
                review_paths[ti] = list(dict.fromkeys(groups[ti] + review_paths[ti]))[:_MAX_REVIEW_RECEIPTS]
            output.append(
                {
                    "transaction_id": txn_id,
                    "receipt_id": None,
                    "confidence": 0.15,
                    "confidence_level": "low",
                    **({"possible_split": True} if ti in groups else {}),
                    "reasoning": (
                        "Two equal payments reconcile to this total. Verify both charges manually."
                        if equal_payments.intersection(groups.get(ti, ())) else
                        "Two card lines add up to this receipt’s base and tip. Verify separate payments." if ti in groups else
                        "Other transactions could use the same payment. Check the original before linking."
                        if ti in ambiguous else
                        "The available evidence did not support a unique match."
                        if review_paths[ti] else
                        "No receipt has enough matching evidence. Check that the receipt is scanned and its fields are correct."
                    ),
                    "review_receipts": review_paths[ti],
                }
            )
            continue

        r_key, payment = assigned[ti]
        score, exact_merchant = candidates[ti][assigned[ti]]
        joint = any(
            other != assigned[ti] and bidders[other] > 1 and value[0] >= score - 0.05
            for other, value in candidates[ti].items()
        ) or any(
            other != ti and options.get(assigned[ti], (0, False))[0] >= score - 0.05
            for other, options in candidates.items()
        )
        conf = round(min(score, 0.79) if joint else score, 4)
        output.append(
            {
                "transaction_id": txn_id,
                "receipt_id": r_key or None,
                "confidence": conf,
                "confidence_level": _confidence_level(conf),
                **({"receipt_payment": payment} if payment else {}),
                "reasoning": (
                    confirmation[ti, r_key] if (ti, r_key) in confirmation else
                    "Other card lines helped resolve competing receipts. Check the assignment before accepting." if joint else
                    "Matched a separately stated card payment by amount, date proximity, and merchant." if payment else
                    "Matched by amount, currency, date proximity, and merchant." if exact_merchant else
                    "Amount, currency, and date agree. Review the merchant's billing-name variant before accepting."
                ),
            }
        )
    return output
