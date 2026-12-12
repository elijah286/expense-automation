"""Optional, on-device location evidence for otherwise tied receipt matches."""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path

from PIL import ExifTags, Image


def _coordinates(latitude: object, longitude: object) -> tuple[float, float] | None:
    try:
        lat, lon = float(str(latitude)), float(str(longitude))
    except ValueError:
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180 and (lat or lon):
        return lat, lon
    return None


def merchant_location(raw: object) -> dict[str, str]:
    """Keep only bounded place names and explicitly supplied coordinates."""
    if not isinstance(raw, dict):
        return {}
    location = {}
    for field in ("city", "region", "country"):
        text = raw.get(field)
        if isinstance(text, str) and 0 < len(clean := " ".join(text.split())) <= 80 and clean.isprintable():
            if clean.casefold() not in ("unknown", "n/a", "not available", "none") and any(c.isalpha() for c in clean):
                location[field] = clean
    if point := _coordinates(raw.get("latitude"), raw.get("longitude")):
        location.update(latitude=str(point[0]), longitude=str(point[1]))
    return location


def _words(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in folded if not unicodedata.combining(c))))


def same_merchant_place(first: object, second: object) -> bool:
    """Compare stated places as a ranking hint, without reading photo metadata."""
    a, b = merchant_location(first), merchant_location(second)
    city = _words(a.get("city", ""))
    qualifiers = [
        _words(a[field]) == _words(b[field])
        for field in ("region", "country") if a.get(field) and b.get(field)
    ]
    return bool(city and city == _words(b.get("city", "")) and qualifiers and all(qualifiers))


def printed_place_matches(location: dict[str, str], vendor: object, text: str) -> bool:
    """Use city plus region/country in the seller's header, not a customer address."""
    city = _words(location.get("city", ""))
    seller = _words(str(vendor or ""))
    qualifiers = [_words(location.get(field, "")) for field in ("region", "country")]
    if not city or not seller or not any(qualifiers):
        return False
    rows = [_words(row) for row in text.splitlines()[:12]]
    for i, row in enumerate(rows):
        if not (row == seller or row.startswith(seller + " ")):
            continue
        for header in rows[i:i + 6]:
            if re.match(r"(?:bill(?:ed)? to|ship(?:ped)? to|deliver(?:ed)? to|customer|cardholder)\b", header):
                break
            if any(f" {city} {part} " in f" {header} " for part in qualifiers if part):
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
        shot_at = exif.get_ifd(ExifTags.IFD.Exif).get(ExifTags.Base.DateTimeOriginal)
        shot_at = shot_at or exif.get(ExifTags.Base.DateTimeOriginal)
        if not isinstance(shot_at, str):
            return False
        try:
            if datetime.strptime(shot_at, "%Y:%m:%d %H:%M:%S").date() != day:
                return False
        except ValueError:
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
