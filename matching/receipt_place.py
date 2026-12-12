"""Corroborate seller location using the receipt alone. No customer or device location."""
from __future__ import annotations

from collections import defaultdict
from difflib import SequenceMatcher
from functools import lru_cache
import re
import unicodedata

from babel.core import get_global
from babel.numbers import get_currency_symbol, get_territory_currencies

from matching.location import merchant_place
from matching.receipt_dates import country_codes, territory_locales

# Require both city and region from the transcription to occur together in the seller header.
_REGIONS = {
    "US": set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV "
              "NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split()),
    "CA": set("AB BC MB NB NL NS NT NU ON PE QC SK YT".split()),
    "MX": set("AGS BC BCS CAMP CHIS CHIH COAH COL CDMX DGO GTO GRO HGO JAL MEX MICH MOR NAY NL OAX "
              "PUE QRO QROO SLP SIN SON TAB TAMPS TLAX VER YUC ZAC".split()),
    "AU": set("ACT NSW NT QLD SA TAS VIC WA".split()),
}
_AIRPORT = re.compile(r"\b(?:airport|aeropuerto|aeroporto|aéroport|flughafen)\b", re.I)
_TRAVEL = re.compile(r"\b(?:boarding|flight|itinerary|passenger|arrival|departure|destination|pickup|dropoff)\b", re.I)


def _words(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text.casefold())
    return " ".join(re.findall(r"[^\W\d_]+", "".join(c for c in folded if not unicodedata.combining(c))))


@lru_cache(maxsize=1)
def _airports() -> tuple[dict[str, str], dict[str, set[str]]]:
    import airportsdata

    names = defaultdict(set)
    codes = {}
    for code, airport in airportsdata.load("IATA").items():
        territory = airport["country"]
        codes[code] = territory
        name = _words(airport["name"]).replace(" ", "")
        if len(name) >= 12:
            names[name].add(territory)
    return codes, names


def _airport_countries(header: list[str], venue: str) -> set[str]:
    if any(_TRAVEL.search(row) for row in header):
        return set()
    countries = set()
    for row in header:
        if len(row) > 512 or not _AIRPORT.search(row):
            continue
        codes, names = _airports()
        # Ignore bare three-letter words (e.g. a currency or part of an address).
        if m := re.fullmatch(r"([A-Z]{3})\s+(?:(?:International|Int['’]?l\.?)\s+)?Airport", row):
            if m[1] in codes:
                countries.add(codes[m[1]])
        printed = _words(row).replace(" ", "")
        countries.update(names.get(printed, ()))
        # A long airport name from the vision model must also appear in the
        # seller header. Tolerate OCR column spill or a single misread letter.
        name = _words(venue).replace(" ", "")
        if name in names and len(name) >= 18 and (
            printed.startswith(name) or SequenceMatcher(None, name, printed).ratio() >= 0.965
        ):
            countries.update(names[name])
    return countries


def seller_context(rows: list[str], location: object) -> str:
    """Return one locally corroborated country, abstaining on ambiguous region codes."""
    place = merchant_place(location)
    city = _words(place.get("city", ""))
    region = place.get("region", "").upper()
    header = [row.strip(" |.\u0060") for row in rows if row.strip()][:12]
    evidence = _airport_countries(header, place.get("venue", ""))
    declared = place.get("country", "").upper()
    if city and (code := re.search(r"(?:^|\s)([A-Z]{2})$", declared)):
        # International address lines can end in both the country name and ISO code.
        if code[1] in get_global("territory_languages") and any(
            f" {city} " in f" {_words(row)} " and row.upper().endswith(" " + code[1]) for row in header
        ):
            evidence.add(code[1])
    if len(city) >= 3 and region:
        label = f" {city} {region.casefold()} "
        if any(label in f" {_words(row)} " for row in header):
            regions = {country for country, codes in _REGIONS.items() if region in codes}
            if len(regions) == 1:
                evidence.update(regions)
    if len(evidence) == 1:
        country = next(iter(evidence))
        if declared and (countries := country_codes(declared)) and country not in countries:
            return ""
        return country
    return ""


def literal_currency(unit: object) -> str:
    """Only symbols identifying a single currency without geographical context."""
    text = str(unit or "").strip().upper()
    code = {"€": "EUR", "₹": "INR", "₽": "RUB", "₺": "TRY", "₴": "UAH", "₫": "VND",
            "฿": "THB", "RMB": "CNY", "US$": "USD", "CA$": "CAD", "MX$": "MXN",
            "AU$": "AUD", "NZ$": "NZD", "CN¥": "CNY", "JP¥": "JPY"}.get(text, text)
    return code if code in get_global("all_currencies") else ""


def compatible_symbol(symbol: object, code: str) -> bool:
    if not symbol:
        return True
    if symbol in ("¥", "￥"):
        return code in {"JPY", "CNY"}
    if symbol == "£":
        return code == "GBP"
    return symbol == "$" and code in _dollar_units()


@lru_cache(maxsize=1)
def _dollar_units() -> set[str]:
    return {code for territory in get_global("territory_languages")
            for code in get_territory_currencies(territory)
            if any(get_currency_symbol(code, locale) == "$" for locale in territory_locales(territory))}


def contextual_currency(symbol: str, territory: str, text: str) -> str:
    if not territory or symbol not in ("", "$", "¥", "￥", "£"):
        return ""
    candidates = get_territory_currencies(territory)
    if len(candidates) != 1:
        return ""
    code = candidates[0]
    if symbol in ("¥", "￥") and code not in {"JPY", "CNY"}:
        return ""
    if symbol == "£" and code != "GBP":
        return ""
    if symbol == "$":
        if not any(get_currency_symbol(code, locale) == "$" for locale in territory_locales(territory)):
            return ""
    # Don't turn an unlabeled foreign receipt or conversion offer into a domestic charge.
    if re.search(r"\b(?:converted|conversion|exchange rate|DCC|FX)\b", text, re.I):
        return ""
    for match in re.finditer(
        r"(?<!\w)(?:[A-Z]{3}(?=[ \t]*[\d$])|[€¥￥₹£$](?=[ \t]*\d[\d,.]*[.,]\d{2}\b))"
        r"|(?<=\d)[ \t]*[A-Z]{3}\b", text,
    ):
        other = match[0].strip()
        if (explicit := literal_currency(other)) and explicit != code:
            return ""
        if other in ("¥", "￥") and code not in {"CNY", "JPY"}:
            return ""
        if other == "£" and code != "GBP":
            return ""
    return code
