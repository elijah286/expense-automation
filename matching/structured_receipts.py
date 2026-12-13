"""Extract verifiable transactions from native document text, independent of the seller."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re
import unicodedata

from matching.money import parse_amount
from matching.payments import MAX_CARD_PAYMENTS, separate_card_payments
from matching.receipt_dates import (
    printed_purchase_date, printed_seller_territory, read_printed_date, seller_header_rows, shows_cancellation,
)
from matching.receipt_place import compatible_symbol, contextual_currency, literal_currency


# Labels describe the role of a row. They do not determine a merchant or category.
_SELLER = re.compile(
    r"(?:merchant|seller|vendor|retailer|store|supplier|sold by|comercio|vendedor|fournisseur)"
    r"(?: name)?\s*[:–-]\s*(.+)", re.I,
)
_ADDRESS = re.compile(r"(?:\d{1,6}\s+[^\d]+|[^\d]+\s+\d{1,6})$", re.I)
_CONFIRMATION = re.compile(
    r"(?:your )?payment (?:of|for) (.+?) to (.{2,100}?) (?:has been |was )?(?:processed|received|completed)\.?", re.I,
)
_BUYER = re.compile(r"\b(?:bill(?:ed)? to|ship(?:ped)? to|guest|customer|passenger|cardholder|account|recipient)\b", re.I)
_HEADINGS = re.compile(
    r"(?:invoice|tax invoice|receipt|order|payment|purchase|summary|credit card receipt|"
    r"total cost|thank you|date|amount|description|payment details)(?: summary| information)?", re.I,
)
_TOTAL = re.compile(
    r"(?:(?:grand|final|invoice|order|sales?|purchase|transaction|net) )?total"
    r"(?: cost| paid| amount| ttc| pagado| cobrado)?|amount paid|gesamt(?:betrag)?|totale|"
    r"montant payé|importe pagado|合計|总计", re.I,
)
_PAYMENT = re.compile(
    r"(?:card |credit card |debit card )?(?:payment(?: amount)?|charged? to card|paid|"
    r"paid by card|amount charged|card charge|pago|paiement|zahlung)", re.I,
)
_BALANCE = re.compile(r"(?:folio |remaining |account |closing )?balance(?: due)?|amount due|saldo", re.I)
_CARD = re.compile(r"(?:payments?\s+)?(?:[a-z][a-z ]{0,22} )?(?:ending (?:in |with )?|[-*x•]+\s*)\d{4}$", re.I)
_DATE = r"(?:\d{1,4}[-./]\d{1,2}[-./]\d{1,4}|[^\W\d_]{3,12}\.? \d{1,2},? \d{4}|\d{1,2} [^\W\d_]{3,12}\.? \d{4})"
_DATED = re.compile(rf"^({_DATE})\s+(.+)$")
_UNIT = r"(?:[A-Z]{2}[$¥]|[A-Z]{3}|[$€£¥￥₹₽₺₩₫])"
_NUMBER = r"(?:\d{1,3}(?:[.,' ]\d{3})+|\d{1,12})(?:[.,]\d{1,4})?"
_PRICE = re.compile(
    rf"(?<!\S)(?P<sign>[-(]?)\s*(?:(?P<unit>{_UNIT})\s*(?P<n>-?{_NUMBER})|"
    rf"(?P<m>{_NUMBER})\s*(?P<suffix>{_UNIT}))(?P<end>\)?)$"
)
_QUANTITY = re.compile(r"(?:(\d{1,3})\s*[x×]\s+(.+)|(.+?)\s+[x×]\s*(\d{1,3}))$", re.I)
_UNSAFE = re.compile(
    r"\b(?:refund(?:ed)?|void(?:ed)?|reversal|estimate|quotation|pending|unpaid|declined|failed|"
    r"pre-?authori[sz]ation|exchange rate|conversion|converted|pro forma)\b", re.I,
)
_ADJUSTMENT = re.compile(r"(?:tax|taxes|sales tax(?:es)?|gratuity|tip|vat|gst|iva|tva|discount)\b", re.I)
_PRIVATE_OR_NON_ITEM = re.compile(
    r"@|://|\d{4}|[$€£¥]|\b(?:auth|confirmation|card|ref|passenger|customer|account|address|guest name|"
    r"room number|payment|balance|total|booking|invoice|transaction id|order number)\b", re.I,
)


@dataclass(frozen=True)
class _Price:
    index: int
    label: str
    amount: Decimal
    unit: str


def _seller_name(value: str) -> bool:
    return bool(2 <= len(value) <= 100 and any(c.isalpha() for c in value)
                and not _HEADINGS.fullmatch(value) and not _BUYER.search(value)
                and not re.search(r"@|://|\d{5}|[:$€]|^\d+\s", value))


def labeled_sellers(rows: list[str]) -> set[str]:
    return {m[1].strip() for row in rows if (m := _SELLER.fullmatch(row.strip()))}


def _seller(rows: list[str]) -> tuple[str, str]:
    """Use labeled sellers or a business name adjacent to its own address."""
    labels = labeled_sellers(rows)
    notices = {m[2] for row in rows if (m := _CONFIRMATION.fullmatch(row))}
    if len(labels | notices) > 1:
        return "", ""
    if labels:
        name = labels.pop()
        text = "\n".join(rows)
        if _seller_name(name) and name in labeled_sellers(seller_header_rows(text)):
            return name, printed_seller_territory(text)
        return "", ""
    # An explicit paid-to statement must also name that supplier in the document.
    for row in rows:
        if (m := _CONFIRMATION.fullmatch(row)) and _seller_name(m[2]) and m[2] in rows:
            i = rows.index(m[2])
            return m[2], printed_seller_territory("\n".join(rows[i:i+5]))
    # Address lines in a letterhead can end with a postal code, followed
    # by a separate region and country line.
    if _seller_name(rows[0]) and len(rows) >= 3 and re.fullmatch(r"[A-Z]{2} US", rows[2]):
        city, _, postal = rows[1].rpartition(",")[2].strip().rpartition(" ")
        if city and printed_seller_territory(f"{city}, {rows[2][:2]} {postal}") == "US":
            return rows[0], "US"
    candidates = {}
    for i, name in enumerate(rows):
        if i >= 12 and i < len(rows) - 12:
            continue
        if not _seller_name(name) or any(_BUYER.search(row) for row in rows[max(0, i-3):i]):
            continue
        following = rows[i+1:i+5]
        if not following or (i and not _ADDRESS.fullmatch(following[0])):
            continue
        country = printed_seller_territory("\n".join(following))
        if country:
            candidates[name] = country
    if len(candidates) == 1:
        return next(iter(candidates.items()))
    if not candidates and _seller_name(rows[0]) and not _ADDRESS.fullmatch(rows[0]) and any(
        _HEADINGS.fullmatch(row) or re.match(r"(?i)^(?:purchase|payment|transaction|sale) date\b", row)
        for row in rows[1:5]
    ):
        return rows[0], ""
    return "", ""


def _prices(rows: list[str]) -> list[_Price]:
    """Rejoin adjacent label, currency and value cells without mixing columns."""
    prices = []
    i = 0
    while i < len(rows):
        start = i
        value = rows[i]
        if i + 1 < len(rows) and re.fullmatch(_UNIT, value) and re.fullmatch(_NUMBER, rows[i+1]):
            i += 1
            value += rows[i]
        i += 1
        m = _PRICE.search(value)
        if not m:
            continue
        unit = m["unit"] or m["suffix"]
        label = value[:m.start()].strip()
        if not label and start and (not prices or prices[-1].index != start-1):
            label = rows[start-1]
            start -= 1
        if (m["sign"] == "(") != bool(m["end"]) or (m["sign"] and (m["n"] or "").startswith("-")):
            return []
        number = parse_amount(m["n"] or m["m"], literal_currency(unit))
        if number is None:
            return []
        amount = Decimal(str(number)) * (-1 if m["sign"] else 1)
        prices.append(_Price(start, label.strip(" *:–"), amount, unit))
    return prices


def _currency(prices: list[_Price], territory: str, text: str) -> tuple[str, bool]:
    codes = {literal_currency(p.unit) for p in prices if p.unit not in ("$", "£", "¥", "￥")}
    symbols = {p.unit for p in prices if p.unit in ("$", "£", "¥", "￥")}
    if "" in codes or len(codes) > 1 or len(symbols) > 1:
        return "", False
    if codes:
        code = codes.pop()
        return (code if all(compatible_symbol(s, code) for s in symbols) else ""), False
    if not symbols:
        return "", False
    return contextual_currency(symbols.pop(), territory, text), True


def _item(price: _Price, currency: str) -> dict | None:
    label = price.label
    qty = None
    if m := _QUANTITY.fullmatch(label):
        label = m[2] or m[3]
        qty = int(m[1] or m[4])
        if not qty:
            return None
    if (not 1 <= len(label) <= 120 or not any(c.isalpha() for c in label)
            or _HEADINGS.fullmatch(label) or _CARD.fullmatch(label) or price.amount <= 0
            or _PRIVATE_OR_NON_ITEM.search(label)):
        return None
    item = {"description": label, "line_total": float(price.amount), "currency": currency}
    if qty:
        item["quantity"] = qty
    return item


def _ledger(prices: list[_Price], territory: str) -> tuple[list[_Price], _Price, str] | None:
    """A paid ledger may end in a zero balance. Require the dated charge rows to sum to its payment."""
    debits = []
    for index, p in enumerate(prices):
        match = _DATED.match(p.label)
        if not match:
            return None
        date, label = match.groups()
        day = read_printed_date(date, seller_territory=territory)
        if not day:
            return None
        if p.amount < 0:
            if not re.search(r"(?i)\b(?:payments?|credit card|card|mc|visa|mastercard|amex)\b", label):
                return None
            if not debits or len(debits) > 100 or sum(row.amount for row in debits) != -p.amount:
                return None
            # Some statements repeat the charges grouped by category before
            # the closing balance. Require a complete, agreeing recap.
            rest = [row for row in prices[index+1:] if not _BALANCE.fullmatch(row.label)]
            if rest and (any(_DATED.match(row.label) for row in rest)
                         or [row.amount for row in rest if row.amount < 0] != [p.amount]
                         or sum(row.amount for row in rest) != 0):
                return None
            return debits, _Price(p.index, "Payment", -p.amount, p.unit), day
        label = re.sub(r"^(?:\d+\s+|charge\s+|fee\s+|tax\s+)", "", label, flags=re.I).strip(" *")
        label = re.sub(r"\s*[-–]?\s*POS #\d+.*$", "", label, flags=re.I)
        debits.append(_Price(p.index, label, p.amount, p.unit))
    return None


def _purchase(
    rows: list[str], prices: list[_Price], territory: str,
) -> tuple[list[_Price], _Price, str, list[_Price]] | None:
    totals = [p for p in prices if _TOTAL.fullmatch(p.label)]
    charges = [p for p in prices if _PAYMENT.fullmatch(p.label)]
    # A second "Amount paid" can corroborate a total, never create a split.
    paid = [p for p in totals if p.label.casefold() in ("amount paid", "total paid", "montant payé", "importe pagado")]
    if len(totals) == 2 and len(paid) == 1 and not charges:
        totals.remove(paid[0])
        charges = paid
    if len(totals) != 1:
        return None
    total, = totals
    parsed_indices = {p.index for p in [total, *charges]}
    for i, row in enumerate(rows):
        if i not in parsed_indices and re.match(
            r"^(?:(?:payment amount|card payment|amount charged|amount paid|grand total|"
            r"total(?! cost\b))(?:\s|:|$)|payment\s*[:$€£¥\d])", row, re.I,
        ):
            return None
    components = [p for p in prices if p != total and p not in charges and not _BALANCE.fullmatch(p.label)]
    subtotals = [p for p in components if p.label.lower() in ("subtotal", "sub-total")]
    items = [p for p in components if p not in subtotals]
    if (total.amount <= 0 or not items or len(items) > 100 or sum(p.amount for p in items) != total.amount
            or any(p.amount < 0 and not _ADJUSTMENT.match(p.label) for p in items)):
        return None
    if subtotals and (len(subtotals) != 1
                      or sum(p.amount for p in items if p.index < subtotals[0].index) != subtotals[0].amount):
        return None
    if charges and (len(charges) > MAX_CARD_PAYMENTS or any(p.amount <= 0 for p in charges)
                    or sum(p.amount for p in charges) != total.amount):
        return None
    day = printed_purchase_date("\n".join(rows), allow_timestamp=not charges, seller_territory=territory)
    if day == "":
        return None
    days = {day} if day else set()
    cards = set()
    for i, p in enumerate(charges):
        previous = rows[p.index-1] if p.index else ""
        if re.fullmatch(_DATE, previous):
            language = {"zahlung": "de", "paiement": "fr", "pago": "es"}.get(p.label.casefold(), "en")
            days.add(read_printed_date(previous, seller_territory=territory, month_language=language))
        if len(charges) > 1:
            end = charges[i+1].index if i+1 < len(charges) else len(rows)
            refs = [r for r in rows[p.index+1:min(end, p.index+5)] if _CARD.fullmatch(r)]
            if len(refs) != 1 or not (day or re.fullmatch(_DATE, previous)):
                return None
            cards.add(refs[0].casefold())
    if len(cards) > 1 or len(days) != 1 or "" in days:
        return None
    return items, total, days.pop(), charges


def _confirmation(rows: list[str], vendor: str, territory: str) -> tuple[list[_Price], _Price, str] | None:
    """Verify a payment notification against its independent invoice rows."""
    notices = [m for row in rows if (m := _CONFIRMATION.fullmatch(row))]
    if len(notices) != 1 or notices[0][2] != vendor:
        return None
    stated = _prices([notices[0][1]])
    if len(stated) != 1 or stated[0].amount <= 0:
        return None
    days = {
        read_printed_date(m[1], seller_territory=territory, month_language="en") for row in rows
        if (m := re.match(rf"^(?:payment date|date paid|paid on|transaction date)\s*:?\s*({_DATE})\b", row, re.I))
    }
    if len(days) != 1 or "" in days:
        return None
    items = _prices(rows)
    if not items or sum(item.amount for item in items) != stated[0].amount:
        return None
    return [_Price(p.index, re.sub(r"^\d+\s+", "", p.label), p.amount, p.unit) for p in items], stated[0], days.pop()


def _rows(text: str) -> list[str]:
    return [" ".join(row.split()) for row in unicodedata.normalize("NFKC", text).splitlines() if row.strip()]


def structured_receipt(text: str, layout: str = "") -> dict | None:
    """Return a complete, reconciled reading or let the configured scanner handle the original."""
    if not text or max(len(text), len(layout)) > 256_000 or shows_cancellation(text, []) or _UNSAFE.search(text):
        return None
    rows = _rows(text)
    if not rows or len(rows) > 2000 or any(len(r) > 512 for r in rows):
        return None
    vendor, territory = _seller(rows)
    if not vendor:
        return None
    # Native order preserves independent columns. Geometric order rejoins
    # date, description and price cells of a ledger or invoice.
    for view in (rows, _rows(layout)):
        if not view or len(view) > 2000 or any(len(r) > 512 for r in view):
            continue
        prices = _prices(view)
        if not prices or any(p.amount != 0 and _BALANCE.fullmatch(p.label) for p in prices):
            continue
        payments = []
        if any(_BALANCE.fullmatch(p.label) for p in prices) and (ledger := _ledger(prices, territory)):
            items, total, day = ledger
            labeled = printed_purchase_date("\n".join(view), allow_timestamp=False, seller_territory=territory)
            if labeled is not None and labeled != day:
                continue
        elif any(_CONFIRMATION.fullmatch(row) for row in view):
            notice = _confirmation(view, vendor, territory)
            if not notice:
                continue
            items, total, day = notice
        elif purchase := _purchase(view, prices, territory):
            items, total, day, payments = purchase
        else:
            continue
        break
    else:
        return None
    currency, inferred = _currency([*prices, total], territory, text)
    if not currency:
        return None
    goods = [_item(p, currency) for p in items if not _ADJUSTMENT.match(p.label)]
    if not goods or any(item is None for item in goods):
        return None
    result = {
        "vendor": vendor, "receipt_date": day, "date_source": "original",
        "currency": currency, "total_amount": float(total.amount), "matched_amount": float(total.amount),
        "structured_text": True, "printed_total_verified": True, "purchased_items": goods, "card_payments": [],
    }
    if territory:
        result["merchant_location"] = {"country": territory}
    if not territory and not labeled_sellers(rows) and vendor == rows[0]:
        result["vendor_from_header"] = True
    if inferred:
        result.update(currency_symbol=total.unit, currency_inferred=True)
    if len(payments) > 1:
        # Card suffixes are compared in memory, never stored in the receipt.
        result["card_payments"] = [
            {"label": f"Payment {i}", "amount": float(p.amount), "currency": currency}
            for i, p in enumerate(payments, 1)
        ]
        if not separate_card_payments(result):
            return None
        result["same_card_payment_total"] = True
    return result
