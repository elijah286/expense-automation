"""Corroborate seller location using the receipt alone. No customer or device location."""
from __future__ import annotations

import csv
import re
import sys
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from babel.core import get_global
from babel.numbers import get_currency_symbol, get_territory_currencies

from matching.location import merchant_place
from matching.receipt_dates import country_codes, territory_locales

# Regional abbreviations can overlap between countries (e.g. WA and BC).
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


@lru_cache(maxsize=1)
def _subdivisions() -> dict[str, set[str]]:
    """Expand printed region names using the existing offline international gazetteer."""
    import airportsdata

    result = defaultdict(set)
    for airport in airportsdata.load("IATA").values():
        name = _words(airport["subd"])
        if len(name) >= 4:
            result[name].add(airport["country"])
    return result


def _region_codes(region: str) -> set[str]:
    if len(region) <= 3:
        return {code for code, regions in _REGIONS.items() if region.upper() in regions}
    return _subdivisions().get(_words(region), set())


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
    # A tax jurisdiction is a seller clue, unlike a license plate, phone or route.
    for row in header:
        if tax := re.search(r"\b([A-Z]{2})\.?\s+(?:STATE|CITY|COUNTY) TAX\b", row.upper()):
            if tax[1] in _REGIONS["US"]:
                evidence.add("US")
        # ISO-prefixed VAT registration (possibly printed as a grouped number).
        if vat := re.search(r"(?:^|\b(?:VAT|TVA|BTW)\s*:?\s*)([A-Z]{2})\s*:?\s*(?:\d[ .:-]?){8,12}$", row):
            if vat[1] in get_global("territory_currencies") and (
                re.match(r"(?:VAT|TVA|BTW)", row) or re.search(r"\b(?:VAT|TVA|BTW)\b", " ".join(header), re.I)
            ):
                evidence.add(vat[1])
    if len(city) >= 3:
        regions = _region_codes(region) if region else set()
        countries = country_codes(declared) if declared else set()
        address = " " + _words(" ".join(header)) + " "
        has_city = f" {city} " in address
        if len(regions) == 1 and (
            f" {city} {_words(region)} " in address or
            # City lost a letter but the punctuation and region survived.
            any(re.fullmatch(r"[^,\d]{3,},\s*" + re.escape(region), row, re.I) for row in header)
        ):
            evidence.update(regions)
        if len(countries) == 1 and has_city and not regions - countries:
            evidence.update(countries)
    if len(evidence) == 1:
        country = next(iter(evidence))
        if declared and (countries := country_codes(declared)) and country not in countries:
            return ""
        return country
    return ""


@lru_cache(maxsize=1)
def _cities() -> dict[str, set[tuple[str, str]]]:
    """Only use the offline index to validate a printed location, never geolocate a user."""
    root = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1] / "packaging" / "build"
    source = root / "orientation" / "cities.csv"
    cities = defaultdict(set)
    if source.is_file():
        with source.open(encoding="utf-8", newline="") as data:
            for name, country, region, state in csv.reader(data):
                key = _words(name)
                cities[key].add((country, region.casefold()))
                if state:
                    cities[key].add((country, _words(state)))
    return cities


def _vendor_country(vendor: str, country: str) -> bool:
    # National trading names often include a localized country name. Only
    # consider it when an independent printed city already identifies that country.
    words = " " + _words(vendor) + " "
    return any(len(name) >= 5 and f" {name} " in words for name in (
        _words(locale.territories.get(country, "")) for locale in territory_locales(country)
    ))


def transcribed_territory(location: object, vendor: object, text: str) -> str:
    """Corroborate a transcribed seller address when OCR missed its small print."""
    place = merchant_place(location)
    city = _words(place.get("city", ""))
    region = place.get("region", "")
    # Readers can put a complete "city, province" line into the city slot.
    combined = re.fullmatch(r"([^,]+),\s*([A-Za-z]{2,3})", place.get("city", ""))
    if combined and not region:
        city, region = _words(combined[1]), combined[2].upper()
    if len(city) < 3 or _TRAVEL.search(text):
        return ""
    if re.search(r"\b(?:bill(?:ed)? to|ship(?:ped)? to|cardholder|customer address|license|plate|passenger)\b", text, re.I):
        return ""
    # Don't override conflicting printed places with a plausible model address.
    if _airport_countries(text.splitlines()[:12], place.get("venue", "")):
        return ""
    if region and any(
        re.fullmatch(r"[^\d,]{3,},?\s+" + re.escape(region), row.strip(), re.I)
        and city not in _words(row) for row in text.splitlines()[:12]
    ):
        return ""
    places = _cities().get(city, set())
    countries = {country for country, _ in places}
    stated = country_codes(place.get("country", ""))
    if region:
        regions = _region_codes(region)
        if stated and regions and stated.isdisjoint(regions):
            return ""
        if len(regions) == 1 and (
            regions == stated
            or (combined and vendor and re.search(r"\d{1,2}:\d{2}\s*[AP]\.?M\b", text, re.I))
            or (regions <= countries and ("US" not in regions or ("US", _words(region)) in places))
        ):
            return next(iter(regions))
    if len(stated) == 1 and isinstance(vendor, str) and (
        stated <= countries or _vendor_country(vendor, next(iter(stated)))
    ):
        return next(iter(stated))
    if len(countries) == 1 and not stated and isinstance(vendor, str):
        country = next(iter(countries))
        if _vendor_country(vendor, country):
            return country
    return ""


def currency_marker(value: object) -> str:
    """Discard missing-value placeholders and card brands adjacent to the amount."""
    unit = str(value or "").strip()
    if unit.upper() in {"NULL", "NONE", "N/A", "UNKNOWN", "MC", "VISA", "MASTERCARD", "AMEX"}:
        return ""
    return unit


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


@lru_cache(maxsize=1)
def _active_currencies() -> set[str]:
    return {code for country in get_global("territory_currencies") for code in get_territory_currencies(country)}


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
            # A street number followed by an abbreviation may look like a
            # historic ISO code. Only active units or actual prices can veto.
            nearby = text[max(0, match.start() - 8):match.end() + 8]
            if explicit in _active_currencies() or re.search(r"\d[.,]\d", nearby):
                return ""
        if other == "$" and not compatible_symbol(other, code):
            return ""
        if other in ("¥", "￥") and code not in {"CNY", "JPY"}:
            return ""
        if other == "£" and code != "GBP":
            return ""
    return code
