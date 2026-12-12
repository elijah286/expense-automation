"""Optional, on-device location evidence for otherwise tied receipt matches."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from PIL import ExifTags, Image


PLACE_FIELDS = ("city", "region", "country", "venue")
SELLER_PLACE_PROMPT = (
    "Copy the seller's printed city, region (state or province), and country. If shown, copy the named "
    "venue or branch in merchant_venue, such as a named airport, station, or terminal. Keep the city and "
    "venue separate. Do not infer either from the merchant name, and omit street addresses, postal codes, "
    "customer addresses, and coordinates. Use null for location fields not stated on the receipt. "
)
_PHOTO_EXTENSIONS = {".jpeg", ".jpg", ".png", ".webp", ".tif", ".tiff", ".heic", ".heif"}


def _coordinates(latitude: object, longitude: object) -> tuple[float, float] | None:
    try:
        lat, lon = float(str(latitude)), float(str(longitude))
    except ValueError:
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180 and (lat or lon):
        return lat, lon
    return None


def merchant_place(raw: object) -> dict[str, str]:
    """Keep bounded seller place names, never coordinates."""
    if not isinstance(raw, dict):
        return {}
    location = {}
    for field in PLACE_FIELDS:
        text = raw.get(field)
        limit = 120 if field == "venue" else 80
        if isinstance(text, str) and 0 < len(clean := " ".join(text.split())) <= limit and clean.isprintable():
            if clean.casefold() not in ("unknown", "n/a", "not available", "none") and any(c.isalpha() for c in clean):
                location[field] = clean
    return location


def scanned_merchant_place(fields: dict) -> dict[str, str]:
    return merchant_place({field: fields.get(f"merchant_{field}") for field in PLACE_FIELDS})


def merchant_location(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    location = merchant_place(raw)
    if point := _coordinates(raw.get("latitude"), raw.get("longitude")):
        location.update(latitude=str(point[0]), longitude=str(point[1]))
    return location


def _words(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in folded if not unicodedata.combining(c))))


def same_merchant_place(first: object, second: object) -> bool:
    """Compare stated places as a ranking hint, without reading photo metadata."""
    a, b = merchant_place(first), merchant_place(second)
    city = _words(a.get("city", ""))
    qualifiers = [
        _words(a[field]) == _words(b[field])
        for field in ("region", "country") if a.get(field) and b.get(field)
    ]
    other_city = _words(b.get("city", ""))
    venue, other_venue = (_words(place.get("venue", "")) for place in (a, b))
    if not all(qualifiers) or (city and other_city and city != other_city):
        return False
    if venue and other_venue:
        return venue == other_venue and (bool(city and other_city) or bool(qualifiers))
    return bool(city and other_city and qualifiers)


def printed_place_matches(location: dict[str, str], vendor: object, text: str) -> bool:
    """Use city plus region/country in the seller's header, not a customer address."""
    city = _words(location.get("city", ""))
    seller = _words(str(vendor or ""))
    qualifiers = [_words(location.get(field, "")) for field in ("region", "country")]
    if not city or not seller or not any(qualifiers):
        return False
    rows = [_words(row) for row in text.splitlines()[:12]]
    venue = _words(location.get("venue", ""))
    for i, row in enumerate(rows):
        if not (row == seller or row.startswith(seller + " ")):
            continue
        headers = []
        for header in rows[i:i + 6]:
            if re.match(r"(?:bill(?:ed)? to|ship(?:ped)? to|deliver(?:ed)? to|customer|cardholder)\b", header):
                break
            headers.append(f" {header} ")
        if (
            any(f" {city} {part} " in header for part in qualifiers if part for header in headers)
            and (not venue or any(f" {venue} " in header for header in headers))
        ):
            return True
    return False


def _exif_degrees(raw: object, ref: object, positive: str, negative: str) -> float | None:
    if ref not in (positive, negative) or not isinstance(raw, (tuple, list)) or len(raw) != 3:
        return None
    try:
        degrees, minutes, seconds = (float(value) for value in raw)
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    if not (0 <= degrees <= 180 and 0 <= minutes < 60 and 0 <= seconds < 60):
        return None
    value = degrees + minutes / 60 + seconds / 3600
    return -value if ref == negative else value


def _exif_capture_day(exif: Image.Exif) -> date | None:
    shot_at = exif.get_ifd(ExifTags.IFD.Exif).get(ExifTags.Base.DateTimeOriginal)
    shot_at = shot_at or exif.get(ExifTags.Base.DateTimeOriginal)
    if isinstance(shot_at, str):
        try:
            return datetime.strptime(shot_at, "%Y:%m:%d %H:%M:%S").date()
        except ValueError:
            pass
    return None


def photo_taken_date(path: Path, on_warning: Callable[[str], None]) -> str:
    """Read the camera's original capture day only, not filesystem dates or GPS."""
    if path.suffix.lower() not in _PHOTO_EXTENSIONS:
        return ""
    try:
        with Image.open(path) as image:
            day = _exif_capture_day(image.getexif())
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        on_warning(f"REVIEW REQUIRED: Could not read the photo taken date for {path.name}.")
        return ""
    return day.isoformat() if day else ""


def photo_near_purchase(path: Path, purchase_date: str, latitude: str, longitude: str) -> bool:
    """A photo supports a location only if taken on the printed purchase day."""
    target = _coordinates(latitude, longitude)
    if not target:
        return False
    try:
        day = date.fromisoformat(purchase_date)
    except ValueError:
        return False
    with Image.open(path) as image:
        exif = image.getexif()
        if _exif_capture_day(exif) != day:
            return False
        gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
        photo = _coordinates(
            _exif_degrees(gps.get(2), gps.get(1), "N", "S"),
            _exif_degrees(gps.get(4), gps.get(3), "E", "W"),
        )
    if photo is None:
        return False
    lat, lon = map(math.radians, target)
    photo_lat, photo_lon = map(math.radians, photo)
    angle = math.sin((photo_lat - lat) / 2) ** 2 + math.cos(lat) * math.cos(photo_lat) * math.sin((photo_lon - lon) / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(min(1.0, angle))) <= 300
