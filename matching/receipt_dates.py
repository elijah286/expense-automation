"""Interpret printed Gregorian receipt dates without the transaction or currency."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timezone
from functools import lru_cache

from babel import Locale, UnknownLocaleError, localedata
from babel.core import get_global
from babel.dates import format_date, get_date_format, get_day_names, get_month_names

from matching.date_labels import GENERIC, INVOICE, PURCHASE, RIDE, DateHeadings


_FORMAT_PART = r"(?:dd?|mm?|gg?|tt?|yy?|yyyy|jj?|jjjj|aa|aaaa)"
_FORMAT = rf"{_FORMAT_PART}[./-]{_FORMAT_PART}[./-]{_FORMAT_PART}"
_FORMAT_LINE = re.compile(
    rf"^(?:(?:date format|formato de fecha|format de date|datumsformat|formato da data|formato data|"
    rf"formato de data|datumformaat|format daty|формат даты|日期格式|日付形式)\s*[:=]\s*)?({_FORMAT})$",
    re.IGNORECASE,
)
_CLOCK = (
    r"(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:[.,]\d{1,6})?)?(?:[ \t]*[AP]\.?[ \t]*M\.?)?"
    r"(?:[ \t]*(?:Z|(?:(?:UTC|GMT)[ \t]*)?[+-](?:[01]?\d|2[0-3])(?::?[0-5]\d)?|\([A-Z]{2,5}\))|[ \t]+(?-i:[A-Z]{2,5}))?"
)
_TIMESTAMP = re.compile(
    rf"(?P<day>.+?)(?:[ \t]*(?:T|[^\w\s:/]{{1,4}})[ \t]*|[ \t]+(?:at[ \t]+)?){_CLOCK}", re.IGNORECASE,
)
_SALE_TIME_LABEL = re.compile(r"^(?:trans(?:action)?|sale)[ \t]+time[ \t]*:[ \t]*", re.IGNORECASE)
_OPEN_TIME_LABEL = re.compile(r"^open(?:ed)?[ \t]*:[ \t]*", re.IGNORECASE)
_CHECK_NUMBER = re.compile(r"\b(?:chk|check)[ \t:#]+\d+\b", re.IGNORECASE)
_NON_PURCHASE_DATE = re.compile(
    r"\b(?:receipt[ \t]*generated[ \t]*on|print(?:ed|ing|\s+date)?|reprint(?:ed)?|generated|valid\s+(?:from|until)|expires?|"
    r"expiry|expiration|due\s+date|check[ -]?(?:in|out)|delivery\s+date|return\s+date|arrival|departure|"
    r"booking date|reservation date|shipping date|service date|impression|imprim[ée]|druckdatum|druckzeit|impresi[oó]n|"
    r"fecha de (?:vencimiento|reserva|entrega|envío|caducidad|llegada|salida)|"
    r"date (?:de (?:réservation|livraison|départ|validité)|d'(?:échéance|arrivée|expiration))|"
    r"fälligkeitsdatum|lieferdatum|buchungsdatum|data (?:de (?:impressão|vencimento|entrega|reserva)|di (?:scadenza|consegna))|"
    r"datum van afdruk|vervaldatum|дата (?:печати|бронирования|доставки)|تاريخ (?:الطباعة|الحجز|الاستحقاق))\b|"
    r"打印日期|列印日期|印刷日時|인쇄일|予約日|有効期限|支払期限|預訂日期|预订日期|到期日|예약일|유효기간",
    re.IGNORECASE,
)
_NUMBERED_REPRINT = re.compile(r"reprint\s*[:#]?\s*\d{1,3}", re.IGNORECASE)
_NUMERIC = re.compile(r"(\d{1,4})\s*([./-])\s*(\d{1,2})\s*\2\s*(\d{1,4})\.?")
_HEADER_DAY = re.compile(
    r"(?:^|[ \t])(\d{1,4}[./-]\d{1,2}[./-]\d{2,4}|[^\W\d_]+\.?[ \t]+\d{1,2},[ \t]*\d{4})$"
)
_HEADER_CLOCK = re.compile(rf"(?:^|[ \t]){_CLOCK}$", re.IGNORECASE)
_EAST_ASIAN_NUMERIC = re.compile(r"(\d{4})\s*[年년]\s*(\d{1,2})\s*[月월]\s*(\d{1,2})\s*[日일]?")
_BUYER_HEADER = re.compile(
    r"^(?:bill(?:ed)? to|ship(?:ped)? to|customer|cardholder|cliente|receptor|"
    r"dados do cliente|datos del (?:cliente|receptor)|acheteur|käufer)\b",
    re.IGNORECASE,
)
_SELLER_COUNTRY = re.compile(
    r"^(?:(?:merchant|seller|vendor|store) )?(?:country|país(?: del vendedor)?|pays|land|paese|"
    r"страна|国|国家|국가|الدولة|देश)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_LOCALE = re.compile(
    r"^(?:(?:date|document|receipt) )?locale\s*:\s*([a-z]{2,3}(?:[-_][a-z]{4})?[-_](?:[a-z]{2}|\d{3}))$",
    re.IGNORECASE,
)
_MEXICAN_RFC = re.compile(
    r"^[ \t]*r\.?f\.?c\.?[ \t]*[:#]?[ \t]*[a-z]{3,4}[ \t]*\d{6}[ \t]*[a-z0-9]{3}\b",
    re.IGNORECASE | re.MULTILINE,
)
_MEXICAN_ADDRESS = re.compile(r"\b(?:m[eé]xico|c\.?[ \t]*p\.?[ \t]*:?[ \t]*\d{5})\b", re.IGNORECASE)
_US_SELLER_ADDRESS = re.compile(
    r"^[^\d,]+,?[ \t]+(?:AK|AL|AR|AZ|CA|CO|CT|DC|DE|FL|GA|HI|IA|ID|IL|IN|KS|KY|LA|"
    r"MA|MD|ME|MI|MN|MO|MS|MT|NC|ND|NE|NH|NJ|NM|NV|NY|OH|OK|OR|PA|RI|SC|SD|TN|TX|"
    r"UT|VA|VT|WA|WI|WV|WY)[ \t]+(?:\d{5}(?:-\d{4})?|(?:\+1[ \t]+)?\([2-9]\d{2}\)[ \t]*[2-9]\d{2}-\d{4})$"
)
_CANADIAN_SELLER_ADDRESS = re.compile(
    r"^[^\d,]+,[ \t]+(?:AB|BC|MB|NB|NL|NS|NT|NU|ON|PE|QC|SK|YT)[ \t]+[A-Z]\d[A-Z][ \t]+\d[A-Z]\d$"
)
_ORDERS = {"dmy", "mdy", "ymd"}


def clean_date_text(text: str) -> str:
    """Treat misread list bullets and other control bytes as gaps. Keep line boundaries."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]+", " ", text)


def _normalized(text: str) -> str:
    return "".join(
        str(unicodedata.decimal(c)) if c.isdecimal() else c
        for c in unicodedata.normalize("NFKC", clean_date_text(text)).replace("’", "'")
        if unicodedata.category(c) != "Cf"
    )


@lru_cache(maxsize=256)
def _locale(id: str) -> Locale | None:
    try:
        return Locale.parse(id.replace("-", "_"))
    except (UnknownLocaleError, ValueError):
        return None


def _order(template: str) -> str:
    order = "".join(part[0] for part in re.split(r"[./-]", template.casefold()))
    order = order.translate(str.maketrans({"a": "y", "t": "d", "g": "d", "j": "y" if "t" in order else "d"}))
    return order if order in _ORDERS else ""


def _locale_order(locale: Locale) -> str:
    pattern = re.sub(r"'[^']*'", "", get_date_format("short", locale=locale).pattern)
    order = "".join(part[0].lower() for part in re.findall(r"y+|M+|d+", pattern))
    return order if order in _ORDERS else ""


@lru_cache(maxsize=256)
def territory_locales(code: str) -> tuple[Locale, ...]:
    languages = get_global("territory_languages").get(code, {})
    national = {
        language for language, info in languages.items()
        if info.get("official_status") in ("official", "de_facto_official")
    }
    if not national and (likely := get_global("likely_subtags").get("und_" + code)):
        national.add(likely.split("_")[0])
    return tuple(
        locale for language in sorted(national)
        if (locale := _locale(f"{language}_{code}") or _locale(language))
    )


@lru_cache(maxsize=1)
def _territory_names() -> dict[str, set[str]]:
    result: dict[str, set[str]] = defaultdict(set)
    known = get_global("territory_languages")
    for id in localedata.locale_identifiers():
        if "_" in id:
            continue
        for code, name in Locale.parse(id).territories.items():
            if code in known:
                result[_normalized(name).casefold()].add(code)
    return result


def country_codes(name: str) -> set[str]:
    if name.upper() in get_global("territory_languages"):
        return {name.upper()}
    if len(name) == 3 and (aliases := get_global("territory_aliases").get(name.upper())):
        return set(aliases)
    return _territory_names().get(name.casefold(), set())


def seller_header_rows(text: str) -> list[str]:
    rows = []
    for row in text.splitlines()[:64]:
        row = row.strip()
        if _BUYER_HEADER.match(row):
            break
        if row:
            rows.append(row)
            if len(rows) == 16:
                break
    return rows


def _header_hints(text: str, seller_territory: str = "") -> tuple[set[str], str, Locale | None, str]:
    rows = seller_header_rows(text)
    territory_codes = {seller_territory} if seller_territory else set()
    declarations = set()
    locales = set()
    for row in rows:
        if match := _FORMAT_LINE.fullmatch(row):
            if order := _order(match[1]):
                declarations.add(order)
        elif match := _LOCALE.fullmatch(row):
            if locale := _locale(match[1]):
                locales.add(locale)
        elif match := _SELLER_COUNTRY.fullmatch(row):
            territory_codes.update(country_codes(match[1]))
        else:
            # OCR can put the timestamp from a second column on the address line.
            address = _HEADER_CLOCK.sub("", row).strip()
            if _US_SELLER_ADDRESS.fullmatch(address):
                territory_codes.add("US")
            elif _CANADIAN_SELLER_ADDRESS.fullmatch(address):
                territory_codes.add("CA")
    header = "\n".join(rows)
    if _MEXICAN_ADDRESS.search(header) and (
        _MEXICAN_RFC.search(header) or re.search(r"\bs\.?\s*a\.?\s+de\s+c\.?\s*v\b", header, re.I)
    ):
        territory_codes.add("MX")
    locale = next(iter(locales)) if len(locales) == 1 else None
    if len(territory_codes) > 1 or len(locales) > 1 or (
        locale and territory_codes and locale.territory not in territory_codes
    ):
        return declarations, "", None, ""
    territory = next(iter(territory_codes), "")
    if locale:
        return declarations, _locale_order(locale), locale, territory
    national = territory_locales(territory) if territory else ()
    orders = {_locale_order(candidate) for candidate in national}
    order = next(iter(orders)) if len(orders) == 1 else ""
    locale = national[0] if len(national) == 1 else None
    return declarations, order, locale, territory


def has_explicit_locale(text: str) -> bool:
    return any(_SELLER_COUNTRY.fullmatch(row) or _LOCALE.fullmatch(row) or _FORMAT_LINE.fullmatch(row)
               or _US_SELLER_ADDRESS.fullmatch(row) or _CANADIAN_SELLER_ADDRESS.fullmatch(row)
               for row in seller_header_rows(text))


def printed_seller_territory(text: str) -> str:
    """Read an agreeing printed seller country or address, not the POS display locale."""
    return _header_hints(_normalized(text))[3]


def _month_key(text: str) -> str:
    return " ".join(_normalized(text).strip(" \t.,/'-").casefold().split())


def _add_months(result: dict[str, set[int]], locale: Locale) -> None:
    for width in ("wide", "abbreviated"):
        for context in ("format", "stand-alone"):
            for month, name in get_month_names(width, context, locale=locale).items():
                key = _month_key(name)
                if key and not any(c.isdigit() for c in key):
                    result[key].add(month)


@lru_cache(maxsize=128)
def _months(locale: Locale | None) -> dict[str, set[int]]:
    names: dict[str, set[int]] = defaultdict(set)
    if locale:
        _add_months(names, locale)
    else:
        for id in localedata.locale_identifiers():
            if "_" not in id:
                _add_months(names, Locale.parse(id))
    return names


def _calendar_date(year: str, month: int, day: int) -> set[date]:
    if len(year) not in (2, 4):
        return set()
    try:
        return {date(int(year) + (2000 if len(year) == 2 else 0), month, day)}
    except ValueError:
        return set()


def _named_date(value: str, locale: Locale | None) -> set[date] | None:
    numbers = list(re.finditer(r"\d+", value))
    if len(numbers) != 2:
        return None
    first, last = numbers
    before, middle, after = (
        _month_key(part) for part in (value[:first.start()], value[first.end():last.start()], value[last.end():])
    )
    if after or bool(before) == bool(middle):
        return None
    name = (before or middle).removeprefix("de ").removesuffix(" de")
    months = (_months(locale).get(name) if locale else None) or _months(None).get(name)
    if not months:
        return None
    year, day = (first[0], last[0]) if len(first[0]) == 4 and not before else (last[0], first[0])
    if len(day) > 2:
        return set()
    return {result for month in months for result in _calendar_date(year, month, int(day))}


_WEEKDAY = re.compile(r"^([^\W\d_]{2,20}(?:-[^\W\d_]+)?)\.?[,]?\s+(.+)$")
_ISO_WEEKDAY = re.compile(r"(\d{4}-\d{2}-\d{2}),\s*([^\W\d_]{2,20})\.?")


@lru_cache(maxsize=1)
def _weekdays() -> dict[str, set[int]]:
    names = defaultdict(set)
    for language in localedata.locale_identifiers():
        if "_" not in language:
            for width in ("wide", "abbreviated"):
                for index, name in get_day_names(width, locale=language).items():
                    names[_month_key(name)].add(index)
    return names


def _calendar_candidates(value: str, *, declared: str = "", region: str = "", locale: Locale | None = None) -> set[date] | None:
    value = re.sub(r"[ \t]+hora[.:]?[ \t]*", " ", value.strip(), flags=re.IGNORECASE)
    if match := _TIMESTAMP.fullmatch(value):
        value = match["day"]
    if suffix := _ISO_WEEKDAY.fullmatch(value):
        # Use the same weekday consistency check as "Fri, 2025-11-14".
        value = f"{suffix[2]}, {suffix[1]}"
    # Try the entire date first. Some month abbreviations are weekdays in other languages.
    days = _dates_without_weekday(value, declared, region, locale)
    if days is None and (prefix := _WEEKDAY.fullmatch(value)):
        if weekdays := _weekdays().get(prefix[1].casefold()):
            days = _dates_without_weekday(prefix[2], declared, region, locale)
            return {day for day in days or () if day.weekday() in weekdays}
    return days


def _dates_without_weekday(value: str, declared: str, region: str, locale: Locale | None) -> set[date] | None:
    if match := _EAST_ASIAN_NUMERIC.fullmatch(value):
        return _calendar_date(match[1], int(match[2]), int(match[3]))
    # Separators often fade independently. Only accept three whole fields and
    # a four-digit year when the separators are mixed or entirely whitespace.
    value = re.sub(r"^(\d{1,2})[ \t./-]+(\d{1,2})[ \t./-]+(\d{4})$", r"\1.\2.\3", value)
    value = re.sub(r"^(\d{4})[ \t./-]+(\d{1,2})[ \t./-]+(\d{1,2})$", r"\1.\2.\3", value)
    if match := _NUMERIC.fullmatch(value):
        parts = match[1], match[3], match[4]

        def in_order(order: str) -> set[date]:
            fields = dict(zip(order, parts))
            if len(fields["m"]) > 2 or len(fields["d"]) > 2:
                return set()
            return _calendar_date(fields["y"], int(fields["m"]), int(fields["d"]))

        if len(parts[0]) == 4:
            return in_order("ymd")
        if declared:
            return in_order(declared)
        options = in_order("dmy") | in_order("mdy")
        if region == "ymd":
            return options | in_order("ymd")
        if len(options) > 1 and region in ("dmy", "mdy"):
            return in_order(region)
        return options
    return _named_date(value, locale)


def _plausible_purchase_day(dates: set[date]) -> str:
    if not dates:
        return ""
    today = datetime.now(timezone.utc).date()
    # A receipt can be a calendar day ahead of UTC, but not farther into the future.
    plausible = {day for day in dates if (day - today).days <= 1}
    return next(iter(plausible)).isoformat() if len(plausible) == 1 else ""


class DateCells:
    """Use the same printed format and seller context for each cell of a document."""

    def __init__(self, text: str = "", seller_territory: str = ""):
        declared, self.region, self.locale, _ = _header_hints(_normalized(text), seller_territory)
        self.conflict = len(declared) > 1
        self.order = next(iter(declared), "")

    def read(self, value: str, month_language: str = "", *, within: set[date] | None = None) -> str | None:
        """Return None for non-date cells, blank for an ambiguous or invalid date."""
        dates = _date_candidates(_normalized(value.strip()), declared=self.order, region=self.region,
                                 locale=self.locale, language=month_language)
        if dates is None:
            return None
        if within is not None:
            dates = dates.intersection(within)
        return "" if self.conflict else _plausible_purchase_day(dates)


def read_printed_date(value: object, *, seller_territory: str = "", month_language: str = "") -> str:
    """Normalize a date when its printed text yields one plausible purchase day."""
    if not isinstance(value, str):
        return ""
    return DateCells(seller_territory=seller_territory).read(value, month_language) or ""


def agreeing_printed_day(first: object, second: object, *, seller_territory: str = "") -> str:
    """Resolve a localized date only when two complete printed readings intersect on one day."""
    if not isinstance(first, str) or not isinstance(second, str):
        return ""
    _, region, locale, _ = _header_hints("", seller_territory)
    a, b = (
        _date_candidates(_normalized(value.strip()[:160]), region=region, locale=locale)
        for value in (first, second)
    )
    return _plausible_purchase_day(a & b) if a and b else ""


_SCREENSHOT_DATE = re.compile(
    r"^(?:screenshot|screen shot|capture d['’]écran|captura de pantalla|bildschirmfoto)[ _-]+"
    r"(\d{4}-\d{2}-\d{2}|\d{8})(?!\d).*\.(?:png|jpe?g|heic|webp)$", re.I,
)
_STATUS_CLOCK = re.compile(r"\d{1,3}\s*%.*\d{1,2}:\d{2}")
_CANCELED = re.compile(
    r"(?:^|[·•|–—-]\s*|(?:status|transaction|trip|payment|ride|viaje|trayecto|estado|trajet|course|statut|"
    r"fahrt|viagem|corrida|corsa|rit|поездка|статус|стан|статус поїздки)\s*:?\s+)"
    r"(?:cancelled|canceled|cancelad[oa]|annulée?|storniert|annullat[oa]|geannuleerd|anulowan[ay]|"
    r"отмен[её]н[ао]?|скасовано|iptal edildi|(?:行程)?已取消|キャンセル済み|취소됨|تم الإلغاء|"
    r"ยกเลิกแล้ว|đã hủy|dibatalkan)[.!]?$", re.I,
)


def shows_cancellation(text: str, facts: object) -> bool:
    """Require a status, not a mention of a cancellation policy or fee."""
    rows = text.splitlines()
    if isinstance(facts, list):
        rows.extend(f.get("original") if isinstance(f, dict) else f for f in facts)
    return any(isinstance(row, str) and _CANCELED.search(row.strip()) for row in rows)


_FIELD_FORMAT = re.compile(rf"^(?:\(({_FORMAT})\)|\[({_FORMAT})\])", re.I)
_LOCAL_TIME = re.compile(
    rf"(?:\s+|[,،·]\s*)(?:(?:at|a las|às|à|um|alle|om|kl\.?|klo|в|о|lúc|เวลา)\s+)?"
    rf"(?:上午|下午|오전\s*|오후\s*)?(?:{_CLOCK}|(?:[01]?\d|2[0-3])\s*h\s*[0-5]\d)"
    rf"(?:\s*(?:Uhr|น\.|ص|م|μ\.μ\.|π\.μ\.))?$", re.I,
)


@lru_cache(maxsize=1)
def _written_patterns() -> dict[str, set[str]]:
    """Index CLDR wording for cells with no language tag, including full weekday forms."""
    patterns = defaultdict(set)
    # Regional spellings (for example, Indian Bengali abbreviations) can
    # differ from the default locale even when the heading is identical.
    for language in set(PURCHASE.languages.values()) | {"bn_IN", "pt_PT", "zh_TW", "es_MX", "en_GB"}:
        for month in range(1, 13):
            for width in ("medium", "long", "full"):
                for day in range(1, 8 if width == "full" else 2):
                    sample = format_date(date(2001, month, day), width, locale=language)
                    key = re.sub(r"\d+", "#", _normalized(sample).casefold())
                    patterns[key].add(language)
    return patterns


def _localized_written_date(value: str, locales: tuple[Locale | None, ...]) -> set[date]:
    """Check CLDR wording such as Russian year suffixes or Vietnamese numbered months.

    Only accept an exact rendering of a full Gregorian date. Numeric order
    must never be inferred from the language of the heading.
    """
    numbers = re.findall(r"\d+", value)
    years = [n for n in numbers if len(n) == 4]
    if len(years) != 1 or len(numbers) not in (2, 3) or not any(c.isalpha() for c in value):
        return set()
    languages = _written_patterns().get(re.sub(r"\d+", "#", value.casefold()), ())
    choices = {str(locale) for locale in locales if locale} | set(languages)
    if not choices:
        return set()
    candidates = set()
    for n in numbers:
        if len(n) <= 2 and 1 <= int(n) <= 31:
            for month in range(1, 13):
                candidates.update(_calendar_date(years[0], month, int(n)))
    return {
        day for day in candidates if any(
            _normalized(format_date(day, width, locale=locale)).casefold() == value.casefold()
            for locale in choices for width in ("medium", "long", "full")
        )
    }


def _date_candidates(
    value: str, *, declared: str = "", region: str = "", locale: Locale | None = None, language: str = "",
) -> set[date] | None:
    """Read a complete date cell, with local time, punctuation and weekday conventions."""
    if len(value) > 160 or not re.search(r"\d+\D+\d", value):
        return None
    value = re.sub(rf"^{_CLOCK}\s+(?=\d)", "", value.strip(), flags=re.I)
    value = _LOCAL_TIME.sub("", value).rstrip(" ,،•-–—")
    if re.search(r"\d{4}", value):
        value = re.sub(r"[, ]+(?:[01]?\d|2[0-3])\.[0-5]\d\.[0-5]\d$", "", value)
    value = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th)\b", r"\1", value, flags=re.I)
    # A printed locale can disambiguate a month abbreviation. A heading
    # supplies vocabulary but must never supply numeric ordering.
    heading_locale = _locale(language) if language else None
    weekdays = None
    for pattern in (r"^(.+?)\s*\(([^()]+)\)$", r"^(.+?)(?:[,،]\s*|\s+)([^,،\d\s]+)$"):
        if suffix := re.fullmatch(pattern, value):
            weekdays = _weekdays().get(_month_key(suffix[2]))
            if weekdays:
                value = suffix[1]
                break
    days = _calendar_candidates(value, declared=declared, region=region, locale=locale or heading_locale)
    if not days:
        days = _localized_written_date(value, (locale, heading_locale)) or days
    # A description can end with a weekday abbreviation in another language.
    # Only check that weekday if what precedes it was actually a date cell.
    if weekdays and days is not None:
        return {day for day in days if day.weekday() in weekdays}
    return days


def _rows(text: str) -> list[str]:
    return [" ".join(row.split()) for row in text.splitlines() if row.strip()]


def _readings(rows: list[str], headings: DateHeadings) -> list[tuple[int, str, str, str]]:
    readings = []
    for index, row in enumerate(rows):
        if not (heading := headings.match(row)):
            continue
        language, value = heading
        if headings is GENERIC and value and value[0].isalpha() and not _date_candidates(value):
            # "Date de réservation" and "Date Description Charges" aren't Date fields.
            continue
        value = value.lstrip(" :|–—-")
        if value.startswith("/") and (second := headings.match(value[1:].lstrip())):
            language, value = second
            value = value.lstrip(" :|–—-")
        order = ""
        if template := _FIELD_FORMAT.match(value):
            order = _order(template[1] or template[2])
            value = value[template.end():].lstrip(" :|–—-")
        if not value and index + 1 < len(rows):
            value = rows[index + 1]
            if headings.match(value):
                continue
            if headings is not GENERIC and (cell := GENERIC.match(value)) and cell[1].startswith((":", "|")):
                value = cell[1].lstrip(":| ")
        # PDF columns can merge a timestamp and a separately labeled masked
        # reference. Never discard an unmasked value or a second date.
        if headings is PURCHASE and re.search(r":\s*[*•Xx]{3,}\d{0,4}$", value):
            for separator in reversed(list(re.finditer(r"\s+", value[:160]))):
                field = value[separator.end():]
                if (re.fullmatch(r"[^\d:]{1,40}:\s*[*•Xx]{3,}\d{0,4}", field)
                        and _date_candidates(value[:separator.start()], language=language) is not None):
                    value = value[:separator.start()]
                    break
        # Unreadable purchase fields block weaker fallbacks. A section heading
        # alone ("Trip details", "Date Description Amount") isn't a date.
        if headings is PURCHASE or (len(value) <= 160 and re.search(r"\d+\D+\d", value)):
            readings.append((index, language, order, value))
    return readings


def conflicting_purchase_labels(text: str) -> bool:
    """An elapsed-time reading cannot override a separate calendar date on the original."""
    labels = _readings(_rows(_normalized(text)), PURCHASE)
    return any(re.search(r"\d+\D+\d+", value) for _, _, _, value in labels)


def _agreed_day(
    readings: list[tuple[int, str, str, str]], header: str, seller_territory: str = "", *, review: bool = False,
) -> str:
    declared, region, locale, _ = _header_hints(header, seller_territory)
    declared.update(order for _, _, order, _ in readings if order)
    if len(declared) > 1:
        return ""
    order = next(iter(declared), "")
    evidence = [_date_candidates(value, language=language, locale=locale, declared=order, region=region) or set()
                for _, language, _, value in readings]
    agreed = set.intersection(*evidence)
    if review and len(agreed) != 1:
        return ""
    return _plausible_purchase_day(agreed)


def suggested_document_date(text: str) -> tuple[str, str] | None:
    """Return a review-only date and its role. A blank day blocks an unsafe guess."""
    text = _normalized(text)
    rows = _rows(text)
    if _readings(rows, PURCHASE):
        return None
    if rides := _readings(rows, RIDE):
        # A destination below the ride heading cannot resolve numeric order.
        header = "\n".join(rows[:rides[0][0]])
        day = "" if shows_cancellation(text, []) else _agreed_day(rides, header, review=True)
        return day, "ride"
    if is_lodging_bill(text) or _BOOKING.search(text) or shows_cancellation(text, []):
        return None
    if invoices := _readings(rows, INVOICE):
        return _agreed_day(invoices, text, review=True), "invoice"
    if not _NON_PURCHASE_DATE.search(text) and (generic := _readings(rows, GENERIC)):
        # An unreadable generic OCR line must not suppress close-up recovery.
        if len(generic) > 1 or _date_candidates(generic[0][3], language=generic[0][1]):
            return _agreed_day(generic, text, review=True), "document"
    return None


def suggested_ride_date(text: str) -> str | None:
    suggestion = suggested_document_date(text)
    return suggestion[0] if suggestion and suggestion[1] == "ride" else None


def _month_day(value: str, locale: Locale | None) -> tuple[str, set[int]] | None:
    """Use a leap year only for validation. Never persist the placeholder year."""
    if stamp := _TIMESTAMP.fullmatch(value):
        value = stamp["day"].strip()
    weekdays = set()
    if match := re.fullmatch(r"(\d{1,2})\s*[月월]\s*(\d{1,2})\s*[日일]", value):
        days = _calendar_date("2000", int(match[1]), int(match[2]))
    else:
        days = _named_date(value + " 2000", locale)
        if not days and (prefix := _WEEKDAY.fullmatch(value)):
            if weekdays := _weekdays().get(prefix[1].casefold()):
                days = _named_date(prefix[2] + " 2000", locale)
    if days and len(days) == 1:
        return next(iter(days)).isoformat()[5:], weekdays
    return None


def contextual_date_fields(
    literal: object, text: str, *, filename: str, capture: str, seller_territory: str = "",
) -> dict:
    """Recover a review suggestion without consulting card lines, file mtime or today's year."""
    text = _normalized(text)
    if _NON_PURCHASE_DATE.search(text) or _BOOKING.search(text):
        return {}
    declared, region, locale, _ = _header_hints(text, seller_territory)
    labels = _readings(_rows(text), PURCHASE)
    if len(declared) > 1 or any(order for _, _, order, _ in labels):
        return {}
    if labels and not locale:
        locale = _locale(labels[0][1])
    values = [value for _, _, _, value in labels]
    if not values:
        # Keep the clock in a device's status bar out of the transaction.
        rows = [row.strip(" \t~") for row in text.splitlines()]
        if any(_STATUS_CLOCK.search(row) for row in rows[:3]):
            return {}
        values = []
        for row in rows:
            if len(row) > 160:
                continue
            label = _CLOSED.match(row) or _TRANS_DATE.match(row) or _SALE_TIME_LABEL.match(row)
            if label:
                row = row[label.end():].strip(" :|*=-.")
            if (label or _TIMESTAMP.fullmatch(row)) and (_month_day(row, locale) or _date_candidates(row)):
                values.append(row)
    model = _normalized(literal[:160]).strip() if isinstance(literal, str) else ""
    if model:
        values.append(model)
    if not values:
        return {}
    partial = [_month_day(value, locale) for value in values]
    if all(partial):
        keys = {item[0] for item in partial}
        if len(keys) != 1:
            return {}
        key = keys.pop()
        result = {"date_month_day": key}
        if not model:
            result["printed_date"] = values[0]
        basis = "photo_year"
        if not capture and (match := _SCREENSHOT_DATE.fullmatch(filename)):
            capture, basis = match[1], "screenshot_year"
        try:
            anchor = date.fromisoformat(capture)
        except ValueError:
            return result
        month, day = map(int, key.split("-"))
        # Include December receipts captured in January. A distant archive
        # screenshot cannot establish the year of an older transaction.
        nearby = {
            d for year in (anchor.year - 1, anchor.year, anchor.year + 1)
            for d in _calendar_date(str(year), month, day) if -1 <= (anchor - d).days <= 90
            and all(not weekdays or d.weekday() in weekdays for _, weekdays in partial)
        }
        if proposed := _plausible_purchase_day(nearby):
            result.update(receipt_date=proposed, date_basis=basis, date_source="transcription_unverified")
        return result
    if not capture or declared or region or any(partial):
        return {}
    # For ambiguous numeric dates every complete reading must allow the
    # same two orders. A capture can endorse one, never supply missing digits.
    candidates = [_date_candidates(value) or set() for value in values]
    if len(candidates[0]) != 2 or any(days != candidates[0] for days in candidates):
        return {}
    if day := _plausible_purchase_day({d for d in candidates[0] if d.isoformat() == capture}):
        return dict(receipt_date=day, date_source="transcription_unverified", date_basis="photo_order")
    return {}


def date_from_literal(
    value: object, text: str, *, seller_territory: str = "", require_ocr: bool = True,
) -> str:
    """Interpret a literal with the printed format or seller locale. Unverified reads require review."""
    if not isinstance(value, str) or not value.strip() or (not text and require_ocr):
        return ""
    literal = _normalized(value.strip()[:160])
    text = _normalized(text)
    # OCR often splits a timestamp between columns or adds a check number.
    if stamp := _TIMESTAMP.fullmatch(literal):
        literal = stamp["day"]
    if require_ocr and (
        _NON_PURCHASE_DATE.search(text) or not re.search(r"(?<!\d)" + re.escape(literal) + r"(?!\d)", text, re.I)
    ):
        return ""
    declared, region, locale, _ = _header_hints(text, seller_territory)
    if len(declared) > 1 or not (declared or region or locale):
        return ""
    dates = _date_candidates(literal, declared=next(iter(declared), ""), region=region, locale=locale)
    day = _plausible_purchase_day(dates) if dates else ""
    # A footer saying "print name" or describing checkout is not a date.
    # Reject an unverified value if the same day is labeled as a non-sale.
    return "" if day and not require_ocr and _matches_non_purchase_day(text, day) else day


def has_possible_printed_date(text: str) -> bool:
    """Detect date-shaped text without deciding whether it is the purchase date."""
    text = _normalized(text)
    # OCR can flatten a sideways receipt into a single long line.
    if re.search(r"(?<!\d)\d{1,2}[ \t]*[^\W\d_]{3,12}\.?[ '\t]+\d{2,4}\s+\d{1,2}:\d{2}\b", text):
        return True
    if any(_date_candidates(literal) for literal in re.findall(r"(?<!\w)\d{1,2}[^\W\d_]{3}\d{2,4}\b", text)):
        return True
    return bool(_NUMERIC.search(text) or _EAST_ASIAN_NUMERIC.search(text)) or any(
        _date_candidates(row) for row in text.splitlines()
    )


def _matches_non_purchase_day(text: str, day: str) -> bool:
    rows = text.splitlines()
    for i, row in enumerate(rows):
        if label := _NON_PURCHASE_DATE.search(row):
            value = re.sub(r"^(?:[ \t:\-]|(?:on|at|date|time)\b)*", "", row[label.end():], flags=re.IGNORECASE)
            if not value and i + 1 < len(rows):
                value = rows[i + 1]
            if any(candidate.isoformat() == day for candidate in _date_candidates(value) or ()):
                return True
    return False


_CLOSED = re.compile(r"^[\s*=|.-]*(?:check\s*closed|paid at|payment time|sale completed)\b", re.I)
_EMBEDDED_STAMP = re.compile(
    rf"(?<![\d./-])(?P<day>\d{{1,4}}[./-]\d{{1,2}}[./-](?:\d{{4}}|\d{{2}}))[ \t]+{_CLOCK}(?!\d)", re.I,
)
_TRANS_DATE = re.compile(r"^trans(?:action)? date\s*:", re.I)
_ORDERED = re.compile(r"^[\s*=|.-]*ordered\s*:", re.I)


def payment_stamp_day(text: str, territory: str) -> str:
    """Read a full calendar date next to a clock, even if OCR lost the punctuation."""
    stamps = re.findall(
        r"(?<!\d)(\d{1,2}[ ./-]+\d{1,2}[ ./-]+\d{4})[ \t]+(?:[01]?\d|2[0-3])[: ]"
        r"[0-5]\d[: -][0-5]\d(?!\d)", _normalized(text),
    )
    days = {d for s in stamps if (d := read_printed_date(s, seller_territory=territory))}
    return days.pop() if len(days) == 1 else ""


def can_recheck_payment_stamp(text: str) -> bool:
    return bool(not _NON_PURCHASE_DATE.search(text) and not _BOOKING.search(text)
                and not _readings(_rows(text), PURCHASE))


# A lodging bill often repeats its checkout day above the line items. A booking
# confirmation, an itinerary and an unlabelled stay range are not bills.
_LODGING = re.compile(
    r"\b(?:folio|room (?:no|number|charge)|stay details|hotel|habitación|chambre|zimmer)\b|房费|房号", re.I,
)
_DEPARTURE = re.compile(
    r"\b(?:departur[eé]|check[ -]?out|salida|départ|abreise|partenza|saída)\b|离店|退房", re.I,
)
_BILL_COLUMNS = re.compile(r"\b(?:charges?|credits?|cargos?|débits?|belastung)\b|借方|贷方", re.I)
_BILL_TOTAL = re.compile(r"\b(?:balance|total|saldo|solde|gesamt(?:betrag)?)\b|余额|合计", re.I)
_BOOKING = re.compile(
    r"\b(?:estimated (?:total|cost|average nightly rate)|not yet confirmed|quotation|pro[ -]?forma|"
    r"booking confirmation|reservation confirmation|reservation cancel(?:led|ed)|itinerary|flight number|"
    r"confirmaci[oó]n de reserva|confirmation de réservation|buchungsbestätigung|conferma (?:di )?prenotazione|"
    r"confirmação de reserva|подтверждение бронирования|تأكيد الحجز)\b|予約確認|预订确认|預訂確認|예약 확인", re.I,
)


def is_lodging_bill(text: str) -> bool:
    """Only use a stay end as a review clue on an itemized account."""
    return bool(
        (_LODGING.search(text) or all(re.search(rf"\b{term}\b", text, re.I)
                                     for term in ("arrival", "charges", "credit", "balance")))
        and _DEPARTURE.search(text) and _BILL_COLUMNS.search(text)
        and _BILL_TOTAL.search(text) and re.search(r"\d+[.,]\d{2}\b", text)
        and not _BOOKING.search(text)
    )


def lodging_bill_date(text: str, *, header: str = "", seller_territory: str = "") -> tuple[str, str] | None:
    """Distinguish a repeated statement date from a checkout-only suggestion.

    Never let a lower-priority clue resolve conflicting payments or a date
    format conflict. Read each view separately so columns cannot bleed across
    the boundary between the original and a focused crop.
    """
    text = _normalized(text)
    if not is_lodging_bill(text) or _readings(_rows(text), PURCHASE):
        return None
    if any(_CLOSED.match(line) or _TRANS_DATE.match(line.strip()) or _SALE_TIME_LABEL.match(line.strip())
           for line in text.splitlines()):
        return None
    declared, region, locale, _ = _header_hints(text, seller_territory)
    if len(declared) > 1:
        return None
    order = next(iter(declared), "")

    def days(value: str) -> set[date]:
        return _date_candidates(value, declared=order, region=region, locale=locale) or set()

    departures: list[set[date]] = []
    statements: list[set[date]] = []
    standalone: set[date] = set()
    for view in (text, _normalized(header)):
        rows = _rows(view)
        for role in (INVOICE, GENERIC):
            for _, language, template, value in _readings(rows[:24], role):
                if template and order and template != order:
                    return None
                if candidates := _date_candidates(value, declared=template or order, region=region,
                                                  locale=locale, language=language):
                    statements.append(candidates)
        for i, row in enumerate(rows):
            if label := _DEPARTURE.search(row):
                value = re.sub(r"^(?:\s|[:：-]|date\b)*", "", row[label.end():], flags=re.I)
                if not value and i + 1 < len(rows):
                    value = rows[i + 1]
                if candidates := days(value):
                    departures.append(candidates)
            elif i < 24 and not _NON_PURCHASE_DATE.search(row):
                if i == 0 or not _NON_PURCHASE_DATE.search(rows[i - 1]):
                    # A date above the charges can share a row with a field in
                    # another column. It can corroborate, never create, a day.
                    if end := _HEADER_DAY.search(row):
                        prefix = row[:end.start()].strip()
                        if not prefix or re.fullmatch(r"(?:company|group|guest) (?:name|code)", prefix, re.I):
                            standalone.update(days(end[1]))
    if not departures:
        return None
    day = _plausible_purchase_day(set.intersection(*departures, *statements))
    if not day:
        return None
    repeated = statements or date.fromisoformat(day) in standalone
    return day, "hotel_bill" if repeated else "hotel_checkout"


def _register_days(
    text: str, *, order: str, region: str, locale: Locale | None,
) -> tuple[list[set[date]], list[set[date]]]:
    """Preserve a legible day even if OCR damaged the adjacent time or split the columns."""
    closed: list[set[date]] = []
    ordered: list[set[date]] = []
    rows = [row.strip() for row in text.splitlines() if row.strip()]
    for i, row in enumerate(rows):
        label = _CLOSED.match(row) or _TRANS_DATE.match(row) or _ORDERED.match(row)
        if not label:
            continue
        value = row[label.end():].strip(" :|*=-.")
        if not value and i + 1 < len(rows):
            value = rows[i + 1]
        if _NON_PURCHASE_DATE.search(value):
            continue
        if days := _date_candidates(value, declared=order, region=region, locale=locale):
            (ordered if label.re is _ORDERED else closed).append(days)
            continue
        if len(list(_NUMERIC.finditer(value))) != 1:
            continue
        if match := _NUMERIC.search(value):
            if match.start() and not _EMBEDDED_STAMP.search(value):
                continue
            days = _date_candidates(match[0], declared=order, region=region, locale=locale)
            if days:
                (ordered if label.re is _ORDERED else closed).append(days)
    return closed, ordered


def _embedded_day(value: str) -> str:
    """Allow OCR column noise without discarding real labels or weekday constraints."""
    stamp = _EMBEDDED_STAMP.search(value)
    if not stamp or len(list(_NUMERIC.finditer(value))) != 1:
        return ""
    if re.search(r"\b(?:open(?:ed)?|entry|arrival|stay|from|until|valid|expiry)\b", value, re.I):
        return ""
    prefix = value[:stamp.start()].strip(" .,:;|*=-")
    if not prefix or re.search(r"\bclosed\b", prefix, re.I):
        return stamp["day"]
    if re.fullmatch(r"[a-zA-Z]{1,2}", prefix) and prefix.casefold() not in _weekdays():
        return stamp["day"]
    return ""


def printed_purchase_date(
    text: str, *, allow_timestamp: bool, fallback_day: str = "", seller_territory: str = "",
) -> str | None:
    """None means no usable evidence; an empty string blocks the model's fallback date."""
    text = _normalized(text)
    labels = _readings(_rows(text), PURCHASE)
    if labels:
        return _agreed_day(labels, text, seller_territory)
    declared, region, locale, _ = _header_hints(text, seller_territory)
    evidence: list[set[date]] = []
    if len(declared) > 1:
        region = ""
    order = next(iter(declared)) if len(declared) == 1 else ""
    # A garage ticket often lists entry first. Prefer the labeled payment or
    # exit to a generic timestamp. Accept a clipped label only on a parking slip.
    if (
        allow_timestamp
        and re.search(r"(?im)^\s*(?:exit|salida|sortie|ausfahrt|uscita|saída|uitrit|出庫|出场)\b", text)
        and re.search(r"(?im)^\s*(?:e?ntry|entered|entrada|entrée|einfahrt|ingresso|inrit|入庫|入场)\b", text)
    ):
        paid = re.findall(
            r"^[ \t]*(?:trans(?:action)?|rans|[^\W\d_]{{1,2}}ns|exit|paid|salida|sortie|ausfahrt|uscita|saída|"
            r"uitrit|出庫|出场)(?: time)?[ \t]*:[ \t]*([^\n]{1,160})$", text, re.I | re.M,
        )
        paid = [s for s in paid if _TIMESTAMP.fullmatch(s.strip()) or _LOCAL_TIME.search(s.strip())]
        if paid:
            candidates = [_date_candidates(s, declared=order, region=region, locale=locale) or set() for s in paid]
            return _plausible_purchase_day(set.intersection(*candidates))
    if allow_timestamp:
        # The actual closing time outranks an unlabeled opening timestamp, including
        # overnight checks. Conflicting payment dates still block automatic selection.
        closed, ordered = _register_days(text, order=order, region=region, locale=locale)
        if closed:
            return _plausible_purchase_day(set.intersection(*closed))
        # An invoice or service timestamp does not establish when the customer paid.
        if suggested_document_date(text) is not None:
            return _plausible_purchase_day(set.intersection(*ordered)) if ordered else None
        rows = text.splitlines()
        check_number = any(_CHECK_NUMBER.search(row) for row in rows[:16])
        opened: list[set[date]] = []
        for i, row in enumerate(rows):
            if _NON_PURCHASE_DATE.search(row):
                # A numbered copy mark after the sale time does not identify another date.
                if evidence and _NUMBERED_REPRINT.fullmatch(row.strip(" \t*-=#|.")):
                    continue
                evidence = ordered
                break
            day = ""
            value = _SALE_TIME_LABEL.sub("", row.strip())
            check_open = check_number and i < 16 and bool(_OPEN_TIME_LABEL.match(value))
            if check_open:
                value = _OPEN_TIME_LABEL.sub("", value)
            if embedded := _embedded_day(value):
                day = embedded
            elif _TIMESTAMP.fullmatch(value) or _LOCAL_TIME.search(value):
                day = value
            elif (
                i < min(16, len(rows) - 1) and (header_day := _HEADER_DAY.search(row.strip()))
                and _HEADER_CLOCK.search(rows[i + 1].strip())
            ):
                day = header_day[1]
            if day and (candidates := _date_candidates(day, declared=order, region=region, locale=locale)):
                (opened if check_open else evidence).append(candidates)
        else:
            evidence = evidence or ordered or opened
    if evidence:
        return _plausible_purchase_day(set.intersection(*evidence))
    return "" if fallback_day and _matches_non_purchase_day(text, fallback_day) else None
