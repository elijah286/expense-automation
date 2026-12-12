from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from datetime import date
from difflib import SequenceMatcher
from functools import lru_cache
import math
import re
from typing import Any
import unicodedata

from expense_match_normalize import parse_to_iso_date
from matching.payments import payment_is_reserved, separate_card_payments


DEFAULT_AMOUNT_TOLERANCE = 0.50
DEFAULT_DATE_WINDOW_DAYS = 3
MAX_PHOTO_DAYS_AFTER = 3
_EXACT_AMOUNT_TOLERANCE = 0.05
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


def _to_amount(value: object) -> float | None:
    s = str(value or "").strip().replace(",", "")
    if not s:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        amount = float(m.group(0))
        if s[:m.start()].rstrip().endswith("(") and s[m.end():].lstrip().startswith(")"):
            amount = -abs(amount)
        return amount if math.isfinite(amount) else None
    except ValueError:
        return None


_BILLING_PREFIX = re.compile(r"^(?:(?:sq|tst|sp|card|paypal|pos)\s*\*+\s*|payment\s+)")
_SPACE_SEPARATED_PROCESSORS = {"sq", "tst"}
_COMPANY_SUFFIXES = {"inc", "llc", "ltd", "corp", "plc", "gmbh"}
_GENERIC_MERCHANTS = {"cafe", "hotel", "market", "parking", "paypal", "restaurant", "square", "store", "unknown"}
_GENERIC_MERCHANT_WORDS = _GENERIC_MERCHANTS | {
    "airport", "company", "coffee", "downtown", "food", "gas", "group", "international",
    "services", "station", "terminal", "the", "travel",
}


def _merchant_tokens(value: object) -> list[str]:
    text = unicodedata.normalize("NFKD", str(value or "").strip().casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = _BILLING_PREFIX.sub("", text)
    tokens = re.findall(r"[^\W_]+", text)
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


def approved_merchant_aliases(
    transactions: list[dict[str, Any]],
    receipts: list[dict[str, Any]],
    approved: dict[str, dict[str, Any]],
    *,
    history: Iterable[dict[str, Any]] = (),
) -> dict[str, str]:
    merchants = {
        str(txn.get("line_id") or "").strip(): _merchant_key(_merchant_tokens(txn.get("merchant_name") or txn.get("merchant")))
        for txn in transactions
    }
    vendors = {
        str(receipt.get("source_file") or "").strip(): _merchant_key(_merchant_tokens(receipt.get("vendor")))
        for receipt in receipts
    }
    seen: dict[str, set[str]] = {}
    for line_id, match in approved.items():
        merchant = merchants.get(line_id)
        vendor = vendors.get(str(match.get("source_file") or "").strip())
        if match.get("approved") and merchant and vendor:
            seen.setdefault(merchant, set()).add(vendor)

    for report in history:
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
            path = approval.get("source_file")
            merchant = _merchant_key(_merchant_tokens(expense.get("merchant")))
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
    "card_charge_conflict", "merchant_location", "photo_taken_date",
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
    """Choose one scan of the same pixels only if the matching evidence agrees."""
    evidence = [_receipt_copy_evidence(scan) for scan in scans]
    if not evidence or any(fields != evidence[0][0] for fields, _ in evidence[1:]):
        return None
    return next((i for i, (_, pre_tip) in enumerate(evidence) if not pre_tip), 0)


def _txn_currency(txn: dict[str, Any]) -> str:
    t_cur = _currency(txn.get("currency"))
    if not t_cur:
        m = re.search(r"[A-Z]{3}", str(txn.get("amount") or ""))
        t_cur = _currency(m.group(0)) if m else ""
    return t_cur


def charge_printed_in_receipt(txn: dict[str, Any], text: str) -> bool:
    amount = _to_amount(txn.get("amount"))
    if amount is None:
        return False
    whole, cents = f"{amount:.2f}".split(".")
    return bool(re.search(rf"(?<![\d.,(-]){re.escape(whole)}[.,]{cents}(?![\d.,])", text))


def _best_amount_delta(txn: dict[str, Any], receipt: dict[str, Any]) -> float | None:
    """Compare only stated amounts in the transaction's currency, not FX estimates."""
    t_amt = _to_amount(txn.get("amount"))
    t_cur = _txn_currency(txn)
    if t_amt is None or not t_cur or receipt.get("card_charge_conflict") is True:
        return None
    deltas: list[float] = []

    nat_cur = _currency(receipt.get("currency"))
    cc_amt = _to_amount(receipt.get("card_charged_amount"))
    cc_cur = _currency(receipt.get("card_charged_currency"))
    total = _to_amount(receipt.get("total_amount"))
    before_tip = _to_amount(receipt.get("pre_tip_amount"))
    current_scan = "card_payments" in receipt or (receipt.get("printed_total_verified") is True and before_tip is not None)
    if current_scan and nat_cur == t_cur and before_tip == t_amt and before_tip != total:
        return None
    if current_scan and cc_cur == nat_cur and cc_amt is not None and cc_amt != total:
        if receipt.get("explicit_card_charge") is not True or cc_amt == before_tip:
            cc_amt = None
    if receipt.get("explicit_card_charge") is True and cc_amt is not None and cc_cur == nat_cur == t_cur:
        # A split tender's overall total is not the amount charged to this card.
        return round(abs(t_amt - cc_amt), 6)

    if nat_cur == t_cur:
        for key in ("matched_amount", "total_amount") if current_scan else ("matched_amount", "total_amount", "subtotal"):
            a = _to_amount(receipt.get(key))
            if a is not None:
                deltas.append(abs(t_amt - a))

    items = receipt.get("line_items")
    if not current_scan and isinstance(items, list):
        all_amts: list[float] = []
        non_tip_amts: list[float] = []
        for item in items:
            amt, currency, is_tip = _item_payment(item, nat_cur)
            if currency != t_cur or amt is None:
                continue
            all_amts.append(amt)
            deltas.append(abs(t_amt - amt))
            if not is_tip:
                non_tip_amts.append(amt)
        # A subtotal can be the sum of the fare and fees, excluding a separate tip.
        if all_amts and len(all_amts) == len(items):
            deltas.append(abs(t_amt - sum(all_amts)))
            if non_tip_amts and len(non_tip_amts) != len(all_amts):
                deltas.append(abs(t_amt - sum(non_tip_amts)))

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

    @property
    def exact_amount(self) -> bool:
        if self.separate_payments:
            return bool(self.receipt_payment)
        return self.amount_delta is not None and self.amount_delta <= _EXACT_AMOUNT_TOLERANCE


def receipt_match_evidence(
    txn: dict[str, Any], receipt: dict[str, Any], merchant_aliases: Mapping[str, str] | None = None,
) -> ReceiptMatchEvidence:
    merchant_tokens = _merchant_tokens(txn.get("merchant_name") or txn.get("merchant"))
    vendor_tokens = _merchant_tokens(receipt.get("vendor"))
    merchant = _merchant_key(merchant_tokens)
    vendor = _merchant_key(vendor_tokens)
    descriptor = _descriptor_words(merchant_tokens)
    known_vendor = (merchant_aliases or {}).get(merchant)
    same = bool(vendor and (vendor == merchant or vendor == known_vendor))
    variant = bool(merchant and vendor and not same and _merchant_variant(merchant_tokens, vendor_tokens))
    if merchant and vendor and not same and descriptor != merchant_tokens:
        # Some Oracle card descriptors lose the asterisk after the processor code.
        variant = variant or vendor == _merchant_key(descriptor) or _merchant_variant(descriptor, vendor_tokens)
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
        receipt.get("card_charge_conflict") or receipt.get("total_amount_conflict") or receipt.get("currency_conflict")
        or (receipt.get("card_payments") and not payments)
    ):
        delta = None
    elif payments:
        amount = _to_amount(txn.get("amount"))
        currency = _txn_currency(txn)
        options = [
            (round(abs(float(p.amount) - amount), 6), p.key)
            for p in payments if amount is not None and p.currency == currency
        ]
        delta, closest = min(options, default=(None, ""))
        if delta == 0:
            payment_key = closest
    else:
        delta = _best_amount_delta(txn, receipt)
    return ReceiptMatchEvidence(
        amount_delta=delta,
        date_gap=abs((t_date - r_date).days) if t_date and r_date else None,
        merchant_matches=same or variant,
        merchant_variant=variant,
        merchant_prefix_matches=_matching_store_prefix(descriptor, vendor_tokens),
        separate_payments=bool(payments),
        receipt_payment=payment_key,
        photo_days_after=photo_days_after,
    )


def amounts_indistinguishable(first: dict[str, Any], second: dict[str, Any]) -> bool:
    currency = _txn_currency(first)
    if not currency or currency != _txn_currency(second):
        return False
    amount, other = _to_amount(first.get("amount")), _to_amount(second.get("amount"))
    return amount is not None and other is not None and round(abs(amount - other), 6) <= 0.05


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
    Leave competing candidates unlinked rather than breaking ties by input order.
    """
    # Phase 1: build scored candidates for every (txn, receipt) pair.
    candidates: dict[tuple[str, str], list[tuple[float, int, bool]]] = {}
    ambiguous: set[int] = set()
    txn_ids: list[str] = []
    review_paths: dict[int, list[str]] = {}

    for ti, txn in enumerate(transactions):
        txn_id = str(txn.get("line_id") or txn.get("transaction_id") or "").strip()
        txn_ids.append(txn_id)
        line_candidates: dict[tuple[str, str], tuple[float, bool]] = {}
        review_candidates: dict[str, tuple[bool, bool, int, int]] = {}
        amount_only: set[str] = set()
        for receipt in receipts:
            r_key = str(receipt.get("source_file") or receipt.get("receipt_id") or "").strip()
            if not r_key:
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

            if not evidence.merchant_matches or delta is None or gap is None or not (near and close):
                continue
            # A billing-name variant is weaker than an exact name or an approved alias.
            if (evidence.merchant_variant or evidence.separate_payments) and not exact:
                continue
            amount_score = 1.0 - delta / max(amount_tolerance, 0.01)
            date_score = 1.0 - gap / max(date_window_days, 1)
            score = 0.55 * amount_score + 0.30 * date_score + 0.15
            if evidence.merchant_variant:
                score = min(score, 0.79)
            entry = (score, not evidence.merchant_variant)
            key = (r_key, payment)
            line_candidates[key] = max(entry, line_candidates.get(key, entry))
        review_paths[ti] = sorted(review_candidates, key=review_candidates.__getitem__)[:_MAX_REVIEW_RECEIPTS]
        if not review_paths[ti] and len(amount_only) == 1:
            review_paths[ti] = list(amount_only)
        ranked = sorted(line_candidates.items(), key=lambda item: item[1], reverse=True)
        if len(ranked) > 1 and ranked[0][1][0] - ranked[1][1][0] < 0.05:
            ambiguous.add(ti)
        elif ranked and ranked[0][1][0] >= 0.60:
            key, (score, exact_merchant) = ranked[0]
            candidates.setdefault(key, []).append((score, ti, exact_merchant))

    txn_result: dict[int, tuple[float, str, str, bool]] = {}
    for (r_key, payment), contenders in candidates.items():
        contenders.sort(reverse=True)
        score, ti, exact_merchant = contenders[0]
        if len(contenders) > 1 and score - contenders[1][0] < 0.05:
            ambiguous.update(index for _, index, _ in contenders)
            continue
        txn_result[ti] = (score, r_key, payment, exact_merchant)

    # Phase 3: build output for every transaction.
    output: list[dict[str, Any]] = []
    for ti in range(len(transactions)):
        txn_id = txn_ids[ti]
        if ti not in txn_result:
            output.append(
                {
                    "transaction_id": txn_id,
                    "receipt_id": None,
                    "confidence": 0.15,
                    "confidence_level": "low",
                    "reasoning": (
                        "Competing receipts or transactions have comparable evidence; choose a receipt manually."
                        if ti in ambiguous else
                        "The available evidence did not support a unique match."
                        if review_paths[ti] else
                        "No receipt has enough matching evidence. Check that the receipt is scanned and its fields are correct."
                    ),
                    "review_receipts": review_paths[ti],
                }
            )
            continue

        score, r_key, payment, exact_merchant = txn_result[ti]
        conf = round(score, 4)
        output.append(
            {
                "transaction_id": txn_id,
                "receipt_id": r_key or None,
                "confidence": conf,
                "confidence_level": _confidence_level(conf),
                **({"receipt_payment": payment} if payment else {}),
                "reasoning": (
                    "Matched a separately stated card payment by amount, date proximity, and merchant." if payment else
                    "Matched by amount, currency, date proximity, and merchant." if exact_merchant else
                    "Amount, currency, and date agree. Review the merchant's billing-name variant before accepting."
                ),
            }
        )
    return output
