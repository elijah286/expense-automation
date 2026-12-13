"""Read Southwest's seat receipt from a searchable PDF in column order."""

from __future__ import annotations

import re
from decimal import Decimal

from matching.payments import MAX_CARD_PAYMENTS
from matching.receipt_dates import printed_seller_territory, read_printed_date, shows_cancellation
from matching.receipt_place import contextual_currency


_PRICE = r"\$\s*([0-9]{1,7}\.\d{2})\b"
_COST = re.compile(r"Total cost Air [-–] [A-Z0-9]{6} ", re.I)
_SEAT = re.compile(r"([A-Za-z -]{1,35} seat) x(\d{1,2}) " + _PRICE + " ", re.I)
_TOTAL = re.compile(r"Total " + _PRICE + " Payment ", re.I)
_PAYMENT = re.compile(
    r"([A-Za-z]{3,9} \d{1,2}, \d{4}) Payment Amount " + _PRICE
    + r" ((?:Mastercard|Visa|American Express|Discover) ending in \d{4})\b", re.I,
)


def southwest_seat_receipt(text: str) -> dict | None:
    """Require the item and payment columns to independently reconcile to the printed total."""
    if "Southwest Airlines" not in text or "Payment information" not in text:
        return None
    # Check the airline's own address. The passenger's route and email timestamp
    # are not evidence of the currency or payment date.
    footer = re.search(r"(?im)^[ \t]*Southwest Airlines[ \t]*$", text)
    if not footer or printed_seller_territory(text[footer.start():]) != "US":
        return None
    if contextual_currency("$", "US", text) != "USD" or shows_cancellation(text, []):
        return None
    body = " ".join(text.split())
    if body.count("Total cost") != 1 or body.count("Payment information") != 1:
        return None
    header = _COST.search(body, body.index("Payment information"))
    if not header:
        return None

    pos = header.end()
    items = []
    subtotal = Decimal(0)
    while row := _SEAT.match(body, pos):
        name, count, price = row.groups()
        if not int(count) or not Decimal(price) or len(items) >= 100:
            return None
        items.append({"description": name, "quantity": int(count), "line_total": float(price), "currency": "USD"})
        subtotal += Decimal(price)
        pos = row.end()
    total = _TOTAL.match(body, pos)
    if not items or not total or Decimal(total[1]) != subtotal:
        return None

    payments = []
    pos = total.end()
    while row := _PAYMENT.match(body, pos):
        if len(payments) >= MAX_CARD_PAYMENTS or not Decimal(row[2]):
            return None
        payments.append(row.groups())
        pos = row.end() + 1
    if (not payments or body.count("Payment Amount") != len(payments)
            or body.count("$") != len(items) + len(payments) + 1
            or sum(Decimal(p[1]) for p in payments) != subtotal):
        return None
    # Compare the masked references in memory only. Do not store passenger,
    # reservation or card identifiers in the extracted fields.
    printed = payments[0][0]
    day = read_printed_date(printed)
    if not day or any(p[0] != printed or p[2] != payments[0][2] for p in payments):
        return None

    result = {
        "vendor": "Southwest Airlines", "receipt_kind": "airline_seats",
        "receipt_date": day, "printed_date": printed, "date_source": "original",
        "currency": "USD", "currency_symbol": "$", "currency_inferred": True, "merchant_location": {"country": "US"},
        "total_amount": float(subtotal), "matched_amount": float(subtotal), "printed_total_verified": True,
        "purchased_items": items, "card_payments": [],
    }
    if len(payments) > 1:
        result["same_card_payment_total"] = True
        result["card_payments"] = [
            {"label": f"Payment Amount {i}", "amount": float(price), "currency": "USD"}
            for i, (_, price, _) in enumerate(payments, 1)
        ]
    return result
