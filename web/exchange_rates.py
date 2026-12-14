"""ECB reference rates and display-only USD estimates for Matching."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import lru_cache
from io import BytesIO, TextIOWrapper
from typing import Literal
from zipfile import BadZipFile, ZipFile

import httpx

from expense_match_normalize import parse_to_iso_date, parse_transaction_amount

_ECB_RATES_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"


class ReferenceRatesUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class UsdReferenceRates:
    eur_rates: dict[date, dict[str, Decimal]]

    def convert(self, amount: Decimal, currency: str, transaction_date: date) -> Decimal | None:
        # Allow weekends and holidays without using future or stale quotes.
        for offset in range(min(8, transaction_date.toordinal())):
            rates = self.eur_rates.get(transaction_date - timedelta(days=offset))
            if rates is not None:
                rate = rates.get(currency)
                if rate is not None:
                    return (amount * rates["USD"] / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                break
        return None


@lru_cache(maxsize=1)
def load_usd_reference_rates(_cache_day: date) -> UsdReferenceRates:
    """Download public historical quotes at most once per day after a successful load."""
    try:
        response = httpx.get(_ECB_RATES_URL, timeout=6.0)
        response.raise_for_status()
        quotes: dict[date, dict[str, Decimal]] = {}
        with ZipFile(BytesIO(response.content)) as archive, archive.open("eurofxref-hist.csv") as data:
            for row in csv.DictReader(TextIOWrapper(data, encoding="ascii")):
                rates = {
                    currency: Decimal(raw)
                    for currency, raw in row.items()
                    if currency and currency != "Date" and raw and raw != "N/A"
                }
                if "USD" not in rates or any(not rate.is_finite() or rate <= 0 for rate in rates.values()):
                    raise ValueError("Invalid ECB reference rate")
                rates["EUR"] = Decimal(1)
                quotes[date.fromisoformat(row["Date"] or "")] = rates
        if not quotes:
            raise ValueError("ECB reference rate history is empty")
    except (httpx.HTTPError, BadZipFile, KeyError, ValueError, InvalidOperation, csv.Error) as exc:
        raise ReferenceRatesUnavailable("Could not load ECB reference rates") from exc
    return UsdReferenceRates(quotes)


@dataclass(frozen=True)
class MatchAmount:
    usd: Decimal | None
    currency: str
    original: str
    status: Literal["posted", "estimated", "mileage_estimate", "pending", "unavailable"]


def matching_amount(
    value: str, currency: str, transaction_date: str, *,
    today: date, rates: UsdReferenceRates | None, rates_unavailable: bool,
) -> MatchAmount:
    parsed = parse_transaction_amount(value, currency)
    if parsed is None:
        currency = currency.strip().upper()
        return MatchAmount(None, currency, value if currency != "USD" else "", "unavailable")
    amount, currency = parsed
    if currency == "USD":
        return MatchAmount(amount, currency, "", "posted")
    original = f"{amount:,f}"
    if not amount:
        return MatchAmount(amount, currency, original, "posted")
    iso_date = parse_to_iso_date(transaction_date)
    if iso_date and (purchase_date := date.fromisoformat(iso_date)) <= today:
        if rates is not None:
            converted = rates.convert(amount, currency, purchase_date)
            if converted is not None:
                return MatchAmount(converted, currency, original, "estimated")
        elif not rates_unavailable:
            return MatchAmount(None, currency, original, "pending")
    return MatchAmount(None, currency, original, "unavailable")


def format_usd(amount: Decimal) -> str:
    return f"{'-' if amount < 0 else ''}${abs(amount):,.2f}"
