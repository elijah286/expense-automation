"""Extract verifiable transactions from native document text, independent of the seller."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re
import unicodedata
from urllib.parse import urlsplit

from matching.date_labels import PURCHASE
from matching.money import parse_amount
from matching.payments import MAX_CARD_PAYMENTS, separate_card_payments
from matching.receipt_dates import (
    DateCells, country_codes, printed_purchase_date, printed_seller_territory, read_printed_date, seller_header_rows,
    shows_cancellation,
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
_BUYER = re.compile(
    r"\b(?:bill(?:ed)? to|ship(?:ped)? to|guest|customer|passenger|cardholder|account|recipient|renter|address)\b",
    re.I,
)
_HEADINGS = re.compile(
    r"(?:invoice|tax invoice|receipt|order|payment|purchase|summary|credit card receipt|"
    r"total cost|thank you|date|amount|description|payment details|page \d+(?: of \d+)?|"
    r"origin|destination|pick-?up|return|drop-?off|departure|arrival|location)(?: summary| information)?", re.I,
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
_CARD = re.compile(
    r"(?:payments?\s+)?(?:[a-z][a-z ]{0,22} )?(?:(?:ending (?:in |with )?|[-*x•]+\s*)\d{4}|\(\d{4}\))$", re.I,
)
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
                and DateCells().read(value) is None
                and not re.search(r"@|://|\d{5}|[:$€]|^\d+\s", value))


def labeled_sellers(rows: list[str]) -> set[str]:
    return {m[1].strip() for row in rows if (m := _SELLER.fullmatch(row.strip()))}


def _printed_provider(rows: list[str], links: tuple[str, ...]) -> str:
    """Corroborate a printed provider name with a document host, never open a link."""
    brands = set()
    for link in links:
        try:
            parsed = urlsplit(link)
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            continue
        labels = parsed.hostname.split(".")
        if (len(labels) >= 2 and re.fullmatch("[a-z][a-z0-9-]{3,40}", labels[-2])
                and re.fullmatch("[a-z]{2,24}", labels[-1])):
            brands.add(labels[-2])
    if not brands:
        return ""
    names = set()
    for i, row in enumerate(rows):
        if row.endswith("-") and i+1 < len(rows):
            row += rows[i+1]
        if _BUYER.search(row) or re.search(r"(?i)\b(?:pay|paid|payment|powered|processed|financed)\b", row):
            continue
        match = re.search(r"(?i)\b(?:with|provided by|supplied by|sold by|from)\s+([^,;.!?]{4,80})(?:[,;.!?]|$)", row)
        if not match:
            continue
        name = match[1].strip()
        if _seller_name(name) and name.split()[0].casefold() in brands:
            names.add(name)
    return names.pop() if len(names) == 1 else ""


def ride_provider(text: str, links: tuple[str, ...]) -> str:
    """Identify a single ride from its fare, printed domain and rider portal links."""
    rows = _rows(text)
    if (len(rows) > 300 or any(len(row) > 512 for row in rows) or labeled_sellers(rows)
            or any(_CONFIRMATION.fullmatch(row) for row in rows)):
        return ""
    # A second receipt or fare is not a continuation of the same trip.
    for pattern in (r"(?:grand )?total\b", r"trip fare\b", r"payments?\b", r"trip details$", r"trip id\b"):
        if sum(bool(re.match(pattern, row, re.I)) for row in rows) != 1:
            return ""

    def domain(url: str) -> tuple[str, str]:
        try:
            parsed = urlsplit(url)
        except ValueError:
            return "", ""
        if parsed.scheme not in ("https", "http") or parsed.username is not None:
            return "", ""
        match = re.fullmatch(r"([a-z0-9-]+)\.([a-z][a-z0-9-]{3,39}\.[a-z]{3,24})", parsed.hostname or "")
        return match.groups() if match else ("", "")

    # A logo may be a graphic and the ride class may omit the brand. Never
    # open a link or infer the seller from a driver, destination or filename.
    hosts = {domain(url) for url in links}
    providers = {host for prefix, host in hosts if prefix in {"help", "support", "riders"}}
    if len(providers) != 1:
        return ""
    provider, = providers
    if ("riders", provider) not in hosts or not ({"help", "support"} & {p for p, h in hosts if h == provider}):
        return ""
    printed = {domain(url)[1] for url in re.findall(r"https?://[^\s]+", text, re.I)}
    return provider.split(".")[0].capitalize() if provider in printed else ""


def _service_country(rows: list[str]) -> str:
    """For a paid local service require two country-marked service locations in agreement."""
    starts = [i for i, row in enumerate(rows) if re.fullmatch(
        r"(?:trip|service|journey|ride|rental|delivery) (?:details|information|locations)", row, re.I,
    )]
    if len(starts) != 1:
        return ""
    section = rows[starts[0]+1:starts[0]+36]
    stops = [i for i, row in enumerate(section) if re.fullmatch(
        r"pickup|pick-up|return|drop-?off|departure|arrival|origin|destination", row, re.I,
    )]
    if not stops:
        stops = [i for i, row in enumerate(section) if re.fullmatch(r"\d{1,2}:\d{2}(?: [AP]M)?", row, re.I)]
    if len(stops) != 2:
        return ""
    codes = set()
    for start, end in zip(stops, [stops[1], len(section)]):
        address = []
        for row in section[start+1:min(start+13, end)]:
            if _BUYER.search(row):
                return ""
            address.append(row)
            if match := re.search(r"(?:^|, )([A-Z]{2,3})$", row):
                countries = country_codes(match[1])
                if len(countries) != 1:
                    continue
                if re.search(r"\b\d{4,6}(?:-\d{4})?,? " + match[1] + "$", " ".join(address)):
                    codes.update(countries)
                    break
        else:
            return ""
    return codes.pop() if len(codes) == 1 else ""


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
        _HEADINGS.fullmatch(row) or PURCHASE.match(row)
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
        # Addresses and product codes can end in an uppercase word and
        # a number. Only a recognized unit can make that a price.
        if (unit.isalpha() and not literal_currency(unit) and not re.search(r"[.,]", m["n"] or m["m"])
                and not _TOTAL.fullmatch(label) and not _PAYMENT.fullmatch(label)):
            continue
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
    codes.update(literal_currency(code) for code in re.findall(
        r"^\s*(?:(?:payment|transaction|invoice|billing) )?currency\s*[:=]\s*([A-Z]{3})\s*$", text, re.I | re.M,
    ))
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
    # Keep the product, omit inline unit prices and percentage rates.
    label = re.sub(rf"\s*\((?:{_UNIT}\s*{_NUMBER}\s*/\s*\w+|{_NUMBER}\s*%)\)$", "", label)
    label = re.sub(rf"\s+\d+ \w+ (?:at|@) {_UNIT}\s*{_NUMBER}\s*/\s*\w+$", "", label)
    if re.fullmatch(r"(?:customer|booking) (?:[a-z-]+ )?(?:fee|surcharge|charge)", label, re.I):
        label = label.split()[-1]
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


def _dated_entry(value: str, dates: DateCells) -> tuple[str, str] | None:
    """Split the leading date cell from a ledger description, keeping words in local dates."""
    for boundary in reversed(list(re.finditer(r"\s+", value[:160]))[:12]):
        day = dates.read(value[:boundary.start()])
        if day is not None:
            return day, value[boundary.end():]
    return None


def _ledger(prices: list[_Price], dates: DateCells) -> tuple[list[_Price], _Price, str] | None:
    """A paid ledger may end in a zero balance. Require the dated charge rows to sum to its payment."""
    debits = []
    for index, p in enumerate(prices):
        entry = _dated_entry(p.label, dates)
        if not entry:
            return None
        day, label = entry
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
            if rest and (any(_dated_entry(row.label, dates) for row in rest)
                         or [row.amount for row in rest if row.amount < 0] != [p.amount]
                         or sum(row.amount for row in rest) != 0):
                return None
            return debits, _Price(p.index, "Payment", -p.amount, p.unit), day
        label = re.sub(r"^(?:\d+\s+|charge\s+|fee\s+|tax\s+)", "", label, flags=re.I).strip(" *")
        label = re.sub(r"\s*[-–]?\s*POS #\d+.*$", "", label, flags=re.I)
        debits.append(_Price(p.index, label, p.amount, p.unit))
    return None


_SETTLED_ON = re.compile(r"(?:amount )?(?:paid|charged|debited) on (.{1,160}?)(?: to| with)?", re.I)


def _counter_total(rows: list[str], i: int) -> bool:
    """Distinguish a nonmonetary usage counter from a second financial total."""
    if i < 2 or not re.fullmatch(r"total:\s*[\d,]+", rows[i], re.I):
        return False
    readings = []
    for label, row in zip(("start(?:ing)?", "end(?:ing)?", "total"), rows[i-2:i+1]):
        match = re.fullmatch(rf"{label}:\s*(\d{{1,3}}(?:,\d{{3}})+|\d+)", row, re.I)
        if not match:
            return False
        readings.append(int(match[1].replace(",", "")))
    return readings[1] - readings[0] == readings[2]


def _card_table(rows: list[str], charges: list[_Price], dates: DateCells) -> tuple[str, list[_Price]] | None:
    """A masked reference identifies a payment only in a dated settlement section."""
    if not 1 <= len(charges) <= MAX_CARD_PAYMENTS:
        return None
    if len({p.label.casefold() for p in charges}) != 1:
        return None
    first = charges[0].index
    if not first:
        return None
    header = rows[first-1]
    if match := _SETTLED_ON.fullmatch(header):
        if len(charges) != 1:
            return None
        p = charges[0]
        # On a settled statement the payment offsets the original purchase.
        return dates.read(match[1], "en") or "", [_Price(first, "Payment", abs(p.amount), p.unit)]
    if not re.fullmatch(r"(?:(?:card )?payments?(?: history| details)?|pagos?|paiements?|zahlungen|pagamentos?|"
                        r"pagamenti|betalingen|płatności|платежи|付款明细|支払い|결제 내역|المدفوعات)\s*:?", header, re.I):
        return None
    language = "en" if header.lower().startswith(("payment", "card")) else ""
    days = set()
    for n, p in enumerate(charges):
        end = charges[n+1].index if n+1 < len(charges) else len(rows)
        stamps = [day for s in rows[p.index+1:min(end, p.index+4)]
                  if (day := dates.read(s, language)) is not None]
        if len(stamps) != 1:
            return None
        days.add(stamps[0])
    if len(days) != 1 or "" in days:
        return None
    return days.pop(), charges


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
    masked = [p for p in prices if _CARD.fullmatch(p.label)]
    if masked and any(p.amount < 0 for p in masked) and not any(
        p.index > masked[-1].index and p.amount == 0 and _BALANCE.fullmatch(p.label) for p in prices
    ):
        return None
    parsed_indices = {p.index for p in [total, *charges]}
    parsed_indices.update(p.index-1 for p in masked if p.index and _SETTLED_ON.fullmatch(rows[p.index-1]))
    for i, row in enumerate(rows):
        if masked and _CARD.fullmatch(row) and not any(p.index == i for p in masked):
            return None
        if i not in parsed_indices and re.match(
            r"^(?:(?:payment amount|card payment|amount charged|amount paid|grand total|"
            r"total(?! cost\b))(?:\s|:|$)|payment\s*[:$€£¥\d])", row, re.I,
        ) and not _counter_total(rows, i):
            return None
    components = [p for p in prices if p != total and p not in charges
                  and p not in masked and not _BALANCE.fullmatch(p.label)]
    subtotals = [p for p in components if p.label.lower() in ("subtotal", "sub-total")]
    items = [p for p in components if p not in subtotals]
    if (total.amount <= 0 or not items or len(items) > 100 or sum(p.amount for p in items) != total.amount
            or any(p.amount < 0 and not _ADJUSTMENT.match(p.label) for p in items)):
        return None
    if subtotals and (len(subtotals) != 1
                      or sum(p.amount for p in items if p.index < subtotals[0].index) != subtotals[0].amount):
        return None
    text = "\n".join(rows)
    day = printed_purchase_date(text, allow_timestamp=not (charges or masked), seller_territory=territory)
    if day == "":
        return None
    dates = DateCells(text, territory)
    if masked:
        if charges or not (table := _card_table(rows, masked, dates)):
            return None
        stamp, payments = table
        if not stamp or (day and day != stamp) or any(p.amount <= 0 for p in payments):
            return None
        if sum(p.amount for p in payments) != total.amount:
            return None
        return items, total, stamp, payments
    if charges and (len(charges) > MAX_CARD_PAYMENTS or any(p.amount <= 0 for p in charges)
                    or sum(p.amount for p in charges) != total.amount):
        return None
    days = {day} if day else set()
    cards = set()
    for i, p in enumerate(charges):
        previous = rows[p.index-1] if p.index else ""
        language = {"zahlung": "de", "paiement": "fr", "pago": "es"}.get(p.label.casefold(), "en")
        stamp = dates.read(previous, language)
        if stamp is not None:
            days.add(stamp)
        if len(charges) > 1:
            end = charges[i+1].index if i+1 < len(charges) else len(rows)
            refs = [r for r in rows[p.index+1:min(end, p.index+5)] if _CARD.fullmatch(r)]
            if len(refs) != 1 or not (day or stamp):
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
    day = printed_purchase_date("\n".join(rows), allow_timestamp=False, seller_territory=territory)
    if not day:
        return None
    items = _prices(rows)
    if not items or sum(item.amount for item in items) != stated[0].amount:
        return None
    return [_Price(p.index, re.sub(r"^\d+\s+", "", p.label), p.amount, p.unit) for p in items], stated[0], day


def _rows(text: str) -> list[str]:
    return [" ".join(row.split()) for row in unicodedata.normalize("NFKC", text).splitlines() if row.strip()]


def _euro_cell(value: str) -> Decimal | None:
    if re.fullmatch(r"(?:\d{1,9}|\d{1,3}(?: \d{3})+),\d{2} (?:€|EUR)", value):
        return Decimal(value.rsplit(" ", 1)[0].replace(" ", "").replace(",", "."))
    return None


def _delegated_invoice(rows: list[str]) -> dict | None:
    """Read a French VAT table only when the issuer and supplier repeat in the footer."""
    if (rows[0] != "Facture" or rows.count("Total HT") != 1 or rows.count("Montant total à payer") != 1
            or any(re.search(r"\b(?:avoir|annulée?|rembours\w*|impayée?|devis|acompte|solde)\b", r, re.I)
                   for r in rows)):
        return None
    header = ["Date de la", "transaction", "Description", "Qté", "TVA", "TVA Montant", "Montant net"]
    if rows.count(header[0]) != 1:
        return None
    start = rows.index(header[0])
    end = rows.index("Total HT")
    if rows[start:start+len(header)] != header or end <= start + len(header):
        return None
    issuers = [(i, m[1]) for i, row in enumerate(rows[:start])
               if (m := re.fullmatch(r"Facture émise par (.+?) pour\s*:", row))]
    if len(issuers) != 1:
        return None
    index, issuer = issuers[0]
    supplier = rows[index+1]
    if (not _seller_name(issuer) or rows[-1].split(" / ")[0] != issuer
            or rows[-2] != f"Facture établie au nom et pour le compte de {supplier} par:"
            or any(_PRICE.search(r) for r in rows[:start])):
        return None

    cells = rows[start+len(header):end]
    if len(cells) % 6 or len(cells) > 600:
        return None
    items, days = [], set()
    subtotal = Decimal(0)
    taxes: dict[str, Decimal] = {}
    for i in range(0, len(cells), 6):
        stamp, description, qty, rate, vat, net = cells[i:i+6]
        days.add(read_printed_date(stamp, month_language="fr"))
        amount = _euro_cell(net)
        if amount is None or not re.fullmatch(r"[1-9]\d{0,2}", qty):
            return None
        item = _item(_Price(i, description, amount, "€"), "EUR")
        if not item:
            return None
        items.append({**item, "quantity": int(qty)})
        subtotal += amount
        if (rate, vat) == ("-", "-"):
            continue
        tax = _euro_cell(vat)
        if tax is None or not re.fullmatch(r"\d{1,2}(?:,\d{1,2})?%", rate):
            return None
        expected = amount * Decimal(rate[:-1].replace(",", ".")) / 100
        if abs(tax - expected) > Decimal("0.005"):
            return None
        taxes[rate] = taxes.get(rate, Decimal(0)) + tax

    if len(days) != 1 or not all(days) or _euro_cell(rows[end+1]) != subtotal:
        return None
    summary = rows[end+2:-2]
    for rate, amount in taxes.items():
        if len(summary) < 2 or summary[0] != f"Total TVA {rate}" or _euro_cell(summary[1]) != amount:
            return None
        summary = summary[2:]
    tax = sum(taxes.values(), Decimal(0))
    total = subtotal + tax
    if len(summary) != 2 or summary[0] != "Montant total à payer" or _euro_cell(summary[1]) != total:
        return None
    # The issuer is a billing-name clue. An invoiced total alone does not
    # establish a separate card charge or an independently paid VAT amount.
    return {
        "vendor": issuer, "vendor_from_header": True, "receipt_date": days.pop(), "date_source": "original",
        "currency": "EUR", "total_amount": float(total), "matched_amount": float(total),
        "subtotal": float(subtotal), **({"tax": float(tax)} if taxes else {}),
        "structured_text": True, "printed_total_verified": True, "purchased_items": items, "card_payments": [],
    }


def structured_receipt(text: str, layout: str = "", *, links: tuple[str, ...] = ()) -> dict | None:
    """Return a complete, reconciled reading or let the configured scanner handle the original."""
    if not text or max(len(text), len(layout)) > 256_000 or shows_cancellation(text, []) or _UNSAFE.search(text):
        return None
    rows = _rows(text)
    if not rows or len(rows) > 2000 or any(len(r) > 512 for r in rows):
        return None
    if invoice := _delegated_invoice(rows):
        return invoice
    vendor, territory = _seller(rows)
    provider = ""
    if not vendor and not labeled_sellers(rows) and not any(_CONFIRMATION.fullmatch(row) for row in rows):
        provider = _printed_provider(rows, links)
        vendor = provider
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
        if any(_BALANCE.fullmatch(p.label) for p in prices) and (
            ledger := _ledger(prices, DateCells("\n".join(view), territory))
        ):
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
    if provider and not payments:
        return None
    service = _service_country(rows) if payments and not territory else ""
    currency, inferred = _currency([*prices, total], territory or service, text)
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
    if provider or (not territory and not labeled_sellers(rows) and vendor == rows[0]):
        result["vendor_from_header"] = True
    if inferred:
        result.update(currency_symbol=total.unit, currency_inferred=True)
        if service:
            result["currency_basis"] = "service_locations"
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
