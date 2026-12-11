"""Extract receipt fields from PDF text or CPU OCR without a network client."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageOps, UnidentifiedImageError

from local_ocr import load_local_ocr

if TYPE_CHECKING:
    from rapidocr import RapidOCR


_PIXELS = 2000
_MAX_PAGES = 12
_MAX_FILE_BYTES = 64 * 1024 * 1024
_MAX_IMAGE_PIXELS = 32_000_000
_CURRENCY = re.compile(r"(?<![A-Z])(?:USD|CAD|EUR|GBP|CHF|AUD|NZD|MXN|BRL|JPY|CNY|INR|HKD|SGD|SEK|NOK|DKK|PLN)(?![A-Z])")
_DOLLAR_CODE = re.compile(r"(?<!\w)(US|CA|AU|NZ|MX|HK|SG)\s*\$")
_DOLLAR_CODES = {"US": "USD", "CA": "CAD", "AU": "AUD", "NZ": "NZD", "MX": "MXN", "HK": "HKD", "SG": "SGD"}
_US_ADDRESS = re.compile(
    r"\b(?:AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|"
    r"NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY)\s+\d{5}(?:-\d{4})?\b"
)
_MONEY = re.compile(r"(?<![\w.,])-?(?:\d{1,3}(?:[., ']\d{3})+|\d+)(?:[.,]\d{2})?(?![\w.,%])")
_PAID = re.compile(
    r"^(?:grand total|final (?:total|amount paid)|total (?:paid|payable|to pay|ttc|paye|a payer)|"
    r"amount paid|amount payable|paid amount|montant (?:paye|total|a payer)|"
    r"net a payer|importe (?:total|pagado)|total (?:pagado|a pagar)|gesamtbetrag|endbetrag|totale pagato)\b"
)
_TOTAL = re.compile(r"^(?:total|totale|totaal|amount due)\b(?!\s+(?:tax|vat|items|savings|change|discount|before|qty)\b)")
_CARD_CHARGE = re.compile(r"^(?:(?:actual )?card charge|amount charged to (?:the |your )?card|charged to card)\b")
_NUMERIC_DATE = re.compile(r"(?<!\d)(\d{1,4})([./-])(\d{1,2})\2(\d{2,4})(?!\d)")
_MONTH_DATE = re.compile(
    r"\b(?:\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})\b"
)
_DATE_LABEL = re.compile(r"^(?:date|fecha|datum|data)\b")
_PAYMENT_DATE = re.compile(
    r"\b(?:purchase date|date of purchase|transaction date|payment date|date paid|paid on|"
    r"fecha de (?:compra|pago)|date d.achat|date de paiement|kaufdatum|zahlungsdatum)\b"
)
_OTHER_DATE = re.compile(
    r"\b(?:printed|print date|check[ -]in|check[ -]out|due date|arrival|departure|"
    r"date d.impression|date d.echeance|fecha de vencimiento)\b"
)
_VENDOR_LABEL = re.compile(r"^(?:merchant|vendor|seller|comercio|commercant)\s*:\s*")
_HEADER_NOISE = re.compile(
    r"^(?:(?:tax |sales |payment |fiscal |customer |card |original |electronic )?"
    r"(?:receipt|invoice|ticket|facture|recu|kassenbon|quittung|recibo)(?:\s|$)|"
    r"welcome\b|thank you\b|bill to\b|copy\b|tel\b|www\b|customer\b|order\b|address\b|"
    r"date\b|subtotal\b|tax\b|currency\b|total\b|amount\b|balance\b|card\b)"
)


def _fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


def _currency_codes(text: str) -> set[str]:
    text = text.upper()
    codes = set(_CURRENCY.findall(text))
    codes.update(_DOLLAR_CODES[prefix] for prefix in _DOLLAR_CODE.findall(text))
    if "€" in text:
        codes.add("EUR")
    if "£" in text:
        codes.add("GBP")
    if re.search(r"\b(?:SFR|FR\.)\s*\d", text):
        codes.add("CHF")
    return codes


def _amount(fragment: str) -> float | None:
    # Remove codes separately to accept common OCR like USD18.50 or 18.50EUR.
    fragment = _CURRENCY.sub(" ", fragment.upper())
    values = set()
    for raw in _MONEY.findall(fragment.replace("−", "-")):
        raw = raw.replace(" ", "").replace("'", "")
        if re.search(r"[.,]\d{2}$", raw):
            raw = re.sub(r"[.,]", "", raw[:-3]) + "." + raw[-2:]
        else:
            raw = re.sub(r"[.,]", "", raw)
        if len(raw) <= 16:
            values.add(float(raw))
    return next(iter(values)) if len(values) == 1 else None


def _choose_charge(
    lines: list[str], labels: tuple[re.Pattern[str], ...], document_currency: str,
) -> tuple[float | None, str]:
    for label in labels:
        hits: set[tuple[float, str]] = set()
        for line in lines:
            found = label.match(_fold(line))
            if not found or found.end() >= len(line):
                continue
            rest = line[found.end():].strip(" :=")
            amt = _amount(rest)
            if amt is not None:
                codes = _currency_codes(line)
                currency = next(iter(codes)) if len(codes) == 1 else document_currency if not codes else ""
                hits.add((amt, currency))
        if hits:
            amounts = {amount for amount, _ in hits}
            currencies = {currency for _, currency in hits if currency}
            if len(amounts) == 1:
                return next(iter(amounts)), next(iter(currencies)) if len(currencies) == 1 else ""
            return None, ""
    return None, ""


def _date_values(line: str) -> set[str]:
    values: set[str] = set()
    for a, separator, b, c in _NUMERIC_DATE.findall(line):
        if len(a) == 4:
            possible = [(int(a), int(b), int(c))]
        elif len(c) in (2, 4):
            y = int(c) if len(c) == 4 else 2000 + int(c)
            possible = [(y, int(a), int(b))]
            if separator == ".":
                possible = [(y, int(b), int(a))]
            else:
                possible.append((y, int(b), int(a)))
        else:
            continue
        for y, m, d in possible:
            try:
                if 1900 <= y <= 2099:
                    values.add(date(y, m, d).isoformat())
            except ValueError:
                continue
    for fragment in _MONTH_DATE.findall(line):
        for fmt in ("%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y"):
            try:
                values.add(datetime.strptime(fragment.replace(",", ""), fmt).date().isoformat())
                break
            except ValueError:
                continue
    return values


def _receipt_date(lines: list[str]) -> str:
    by_rank: dict[int, set[str]] = {}
    for line in lines:
        text = _fold(line)
        if _OTHER_DATE.search(text):
            continue
        rank = 3 if _PAYMENT_DATE.search(text) else 2 if _DATE_LABEL.match(text) else 1
        if rank == 1 and not (_NUMERIC_DATE.match(line) or _MONTH_DATE.match(line)):
            continue
        dates = _date_values(line)
        if dates:
            by_rank.setdefault(rank, set()).update(dates)
    if not by_rank:
        return ""
    best = by_rank[max(by_rank)]
    return next(iter(best)) if len(best) == 1 else ""


def _vendor(lines: list[str]) -> str:
    for line in lines[:8]:
        marker = _VENDOR_LABEL.match(_fold(line))
        if marker:
            return line[marker.end():].strip()[:100]
    for line in lines[:8]:
        if (
            3 <= len(line) <= 100 and sum(c.isalpha() for c in line) >= 3
            and not _HEADER_NOISE.match(_fold(line)) and not _date_values(line) and not _PAYMENT_DATE.search(_fold(line))
            and not _US_ADDRESS.search(line.upper()) and not re.search(r"[@:\d]{2}|^\d|https?://", line)
            and not re.search(r"\b(?:street|avenue|road|suite|vat|tax id|fiscal|c\.?v\.?)$", _fold(line))
        ):
            return line
    return ""


def extract_receipt_fields(raw_lines: Iterable[str]) -> dict:
    lines = [" ".join(line.split()) for line in raw_lines if line.strip()]
    currencies = set().union(*(_currency_codes(line) for line in lines))
    document_currency = next(iter(currencies)) if len(currencies) == 1 else ""
    if not currencies and any("$" in line for line in lines) and any(_US_ADDRESS.search(line.upper()) for line in lines):
        document_currency = "USD"
    total, currency = _choose_charge(lines, (_PAID, _TOTAL), document_currency)
    card_charge, card_currency = _choose_charge(lines, (_CARD_CHARGE,), "")
    fields = {
        "vendor": _vendor(lines),
        "receipt_date": _receipt_date(lines),
        "total_amount": total,
        "currency": currency or document_currency,
    }
    if currency and card_currency and card_currency != currency and card_charge is not None:
        fields.update(card_charged_amount=card_charge, card_charged_currency=card_currency)
    missing = [label for key, label in (
        ("vendor", "merchant"), ("receipt_date", "purchase date"),
        ("total_amount", "total"), ("currency", "currency"),
    ) if fields[key] is None or fields[key] == ""]
    fields["notes"] = (
        f"On-device scan: verify {', '.join(missing)} manually." if missing else
        "Scanned on this device. Review the extracted fields before submitting."
    )
    fields["matched_amount"] = total
    return fields


def _text_rows(boxes: Iterable[tuple[float, float, float, str]]) -> list[str]:
    rows: list[str] = []
    current: list[tuple[float, str]] = []
    center = height = 0.0
    for x, top, bottom, text in sorted(boxes, key=lambda box: (box[1] + box[2], box[0])):
        mid, new_height = (top + bottom) / 2, bottom - top
        if current and abs(mid - center) > min(new_height, height) * 0.6:
            rows.append(" ".join(text for _, text in sorted(current)))
            current = []
        if not current:
            center, height = mid, new_height
        current.append((x, text))
    if current:
        rows.append(" ".join(text for _, text in sorted(current)))
    return rows


def _image_text(image: Image.Image, engine: RapidOCR) -> list[str]:
    image.thumbnail((_PIXELS, _PIXELS))
    result = engine(image.convert("RGB"), text_score=0.70)
    if result.boxes is None:
        return []
    return _text_rows(
        (float(box[:, 0].min()), float(box[:, 1].min()), float(box[:, 1].max()), text)
        for box, text in zip(result.boxes, result.txts or ())
    )


def _document_text(
    path: Path, get_engine: Callable[[], RapidOCR], cancelled: Callable[[], bool],
) -> list[str]:
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise RuntimeError(f"{path.name} is too large for local scanning (limit: 64 MiB).")
    if path.suffix.lower() == ".pdf":
        import pymupdf

        with pymupdf.open(path) as document:
            if document.needs_pass or len(document) > _MAX_PAGES:
                raise RuntimeError(f"{path.name} must be an unlocked PDF with at most {_MAX_PAGES} pages.")
            lines: list[str] = []
            for page in document:
                if cancelled():
                    break
                page_text = _text_rows((x0, y0, y1, word) for x0, y0, _, y1, word, *_ in page.get_text("words"))
                if sum(ch.isalnum() for row in page_text for ch in row) < 25:
                    scale = min(3.0, _PIXELS / max(page.rect.width, page.rect.height))
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                    page_text = _image_text(Image.frombytes("RGB", (pix.width, pix.height), pix.samples), get_engine())
                lines.extend(page_text)
            return lines
    try:
        with Image.open(path) as image:
            if image.width * image.height > _MAX_IMAGE_PIXELS or getattr(image, "n_frames", 1) != 1:
                raise RuntimeError(f"{path.name} must be a single image of at most 32 megapixels.")
            return _image_text(ImageOps.exif_transpose(image), get_engine())
    except (UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise RuntimeError(f"Could not read {path.name} locally. Try a JPEG, PNG or PDF.") from exc


def analyze_receipts_locally(
    receipt_paths: list[str],
    app_dir: Path,
    *,
    on_status: Callable[[str], None],
    cancel_check: Callable[[], bool],
    on_each: Callable[[dict], None] | None = None,
) -> list[dict]:
    engine: RapidOCR | None = None

    def get_engine() -> RapidOCR:
        nonlocal engine
        if engine is None:
            engine = load_local_ocr(app_dir)
        return engine

    analyses: list[dict] = []
    for source in receipt_paths:
        if cancel_check():
            break
        path = Path(source)
        on_status(f"Scanning on this device: {path.name}")
        lines = _document_text(path, get_engine, cancel_check)
        if cancel_check():
            break
        parsed = {**extract_receipt_fields(lines), "source_file": source, "analysis_source": "local"}
        analyses.append(parsed)
        if on_each:
            on_each(parsed)
    return analyses
