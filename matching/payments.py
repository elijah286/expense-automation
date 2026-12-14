"""Identify separately settled card payments without inferring a split from item prices."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Set
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from matching.receipt_place import compatible_symbol, literal_currency


_PAID = re.compile(r"\b(?:paid|charged|charge|payment|debited|pago|cobrad[oa]|cargad[oa]|paye|debite|bezahlt|belastet)\b")
_NOT_PAID = re.compile(r"\b(?:authorization|authorisation|pre.tip|subtotal|pending|estimate\w*|quote|total)\b")
MAX_CARD_PAYMENTS = 4
CARD_CHARGE_LABEL = (
    r"(?:(?:actual |final )?card (?:charge(?:d)?|payment)|(?:amount )?charged to (?:the |your )?card|"
    r"(?:paid|payment) (?:by|with) (?:credit |debit )?card|"
    r"pago con tarjeta|importe (?:cargado|cobrado) a (?:la )?tarjeta)"
)
_CARD_LABEL = re.compile(CARD_CHARGE_LABEL, re.IGNORECASE)


def is_explicit_card_label(value: object) -> bool:
    return isinstance(value, str) and _CARD_LABEL.fullmatch(value.strip().rstrip(":")) is not None


@dataclass(frozen=True)
class CardPayment:
    amount: Decimal
    currency: str
    label: str
    repeated_amount: bool = False

    @property
    def key(self) -> str:
        suffix = ":" + _label_key(self.label) if self.repeated_amount else ""
        return f"{self.currency}:{self.amount.normalize():f}{suffix}"


def _number(value: object) -> Decimal | None:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount.copy_abs() >= 10**12 or amount.quantize(Decimal("0.000001")) != amount:
        return None
    return amount


def _label_key(label: str) -> str:
    normal = unicodedata.normalize("NFKD", label.casefold())
    return " ".join("".join(c for c in normal if not unicodedata.combining(c)).split())


def _paid_label(value: object) -> str:
    if not isinstance(value, str):
        return ""
    label = " ".join(value.split())
    key = _label_key(label)
    if len(label) <= 60 and not re.search(r"\d{2,}", label) and _PAID.search(key) and not _NOT_PAID.search(key):
        return label
    return ""


def separate_card_payments(receipt: dict[str, Any]) -> tuple[CardPayment, ...]:
    """Require distinct paid labels and amounts that reconcile to the stated total."""
    raw = receipt.get("card_payments")
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_CARD_PAYMENTS:
        return ()
    total = _number(receipt.get("total_amount"))
    currency = str(receipt.get("currency") or "").strip().upper()
    if total is None or total == 0 or not re.fullmatch(r"[A-Z]{3}", currency):
        return ()
    payments = []
    labels = set()
    for row in raw:
        if not isinstance(row, dict) or str(row.get("currency") or "").strip().upper() != currency:
            return ()
        label = _paid_label(row.get("label"))
        key = _label_key(label)
        amount = _number(row.get("amount"))
        if (
            not label or key in labels or amount is None or amount == 0 or amount.is_signed() != total.is_signed()
        ):
            return ()
        labels.add(key)
        payments.append(CardPayment(amount, currency, label))
    if sum(p.amount for p in payments) != total:
        return ()
    return tuple(
        CardPayment(p.amount, p.currency, p.label, sum(other.amount == p.amount for other in payments) > 1)
        for p in sorted(payments, key=lambda p: (p.amount, _label_key(p.label)))
    )


def normalize_card_payments(receipt: dict[str, Any]) -> None:
    raw = receipt.get("card_payments")
    reported = [
        row for row in raw if isinstance(row, dict) and _paid_label(row.get("label"))
    ] if isinstance(raw, list) else []
    # A reader may transcribe the printed symbol on the payment row and an
    # ISO code on the total. Resolve only against an independently known unit.
    native = literal_currency(receipt.get("currency"))
    symbol = receipt.get("currency_symbol")
    known = _number(receipt.get("card_charged_amount"))
    known_currency = str(receipt.get("card_charged_currency") or "").strip().upper()
    if not receipt.get("currency_conflict") and not receipt.get("currency_unrecognized"):
        for i, row in enumerate(reported):
            unit = str(row.get("currency") or "").strip()
            code = literal_currency(unit)
            if not code and unit:
                if known is not None and known == _number(row.get("amount")) and compatible_symbol(unit, known_currency):
                    code = known_currency
                elif native and compatible_symbol(unit, native):
                    code = native
            if code:
                reported[i] = {**row, "currency": code}
    receipt["card_payments"] = reported
    payments = separate_card_payments(receipt)
    if len(reported) == 1:
        charge = reported[0]
        amount = _number(charge.get("amount"))
        currency = str(charge.get("currency") or "").strip().upper()
        final = _number(receipt.get("total_amount"))
        if amount is not None and (
            (amount, currency) == (known, known_currency) or (amount, currency) == (final, native)
            or (not native and amount == final and currency == symbol and symbol in ("$", "¥", "￥", "£"))
        ):
            reported = []
        elif amount is not None and known is None and re.fullmatch(r"[A-Z]{3}", currency) and is_explicit_card_label(charge.get("label")):
            receipt.update(card_charged_amount=float(amount), card_charged_currency=currency, explicit_card_charge=True)
            reported = []
    if reported and not payments:
        receipt["card_charge_conflict"] = True
    receipt["card_payments"] = [
        {"amount": float(payment.amount), "currency": payment.currency, "label": payment.label}
        for payment in payments
    ]


def is_paired_payment(match: dict) -> bool:
    return str(match.get("receipt_payment", "")).startswith("pair:")


def verified_pair_keys(scan: dict) -> tuple[str, ...]:
    """Two units of capacity for one verified ledger. Their order does not identify individual nights."""
    pair = scan.get("verified_pair")
    hint = scan.get("equal_payment_hint")
    if not isinstance(pair, dict) or not pair or not isinstance(hint, dict) or any(scan.get(k) for k in (
        "transaction_canceled", "incomplete_pages", "card_charge_conflict", "card_payments", "explicit_card_charge",
        "currency_conflict", "currency_unrecognized", "total_amount_conflict", "vendor_conflict", "date_conflict",
    )):
        return ()
    unit = literal_currency(hint.get("currency"))
    amount = _number(hint.get("amount"))
    if (not unit or scan.get("currency") not in (unit, "", None) or not amount or amount <= 0
            or _number(scan.get("total_amount")) != 2 * amount or scan.get("card_charged_amount") is not None
            or not pair.get("category")):
        return ()
    try:
        day = date.fromisoformat(pair["date"])
    except (KeyError, TypeError, ValueError):
        return ()
    return tuple(f"pair:{day}:{unit}:{amount.normalize():f}:{i}" for i in (1, 2))


def payment_is_reserved(reservations: Mapping[str, Set[str]], path: str, payment: str) -> bool:
    used = reservations.get(path)
    return bool(used and (not payment or "" in used or payment in used))


def payment_reference(match: dict[str, Any]) -> dict[str, str]:
    payment = match.get("receipt_payment")
    return {"receipt_payment": payment} if isinstance(payment, str) and payment else {}


def receipt_reservations(
    analyses: list[dict[str, Any]], approved: dict[str, dict[str, Any]], matches: dict[str, dict[str, Any]],
    *, excluding: str = "", include_low_confidence: bool = False,
) -> dict[str, set[str]]:
    """Reserve the whole file when the saved payment no longer has matching evidence."""
    by_path = {str(receipt.get("source_file") or "").strip(): receipt for receipt in analyses}
    available_payments: dict[str, set[str]] = {}
    reserved: dict[str, set[str]] = {}
    for entries, field in ((approved, "source_file"), (matches, "best_receipt")):
        for lid, match in entries.items():
            path = str(match.get(field) or "").strip()
            if not path or lid == excluding:
                continue
            if field == "best_receipt" and not include_low_confidence:
                try:
                    if not float(match.get("confidence") or 0) >= 0.60:
                        continue
                except (TypeError, ValueError):
                    continue
            payment = payment_reference(match).get("receipt_payment", "")
            if payment:
                if path not in available_payments:
                    scan = by_path.get(path, {})
                    available_payments[path] = (
                        set() if scan.get("card_charge_conflict") else {p.key for p in separate_card_payments(scan)}
                    )
                    available_payments[path].update(verified_pair_keys(scan))
                if payment not in available_payments[path]:
                    payment = ""
            reserved.setdefault(path, set()).add(payment)
    # Different exports of a reconciled text PDF share the same payment slots.
    copies: dict[str, list[str]] = {}
    for source, receipt in by_path.items():
        if key := receipt.get("document_text_hash"):
            copies.setdefault(key, []).append(source)
    for paths in copies.values():
        if len(paths) > 1 and (used := set().union(*(reserved.get(p, ()) for p in paths))):
            for path in paths:
                reserved[path] = used.copy()
    return reserved
