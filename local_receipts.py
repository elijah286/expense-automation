"""Use the on-device vision reader on photos and rendered PDF pages."""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable, Iterator
from datetime import date, datetime
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from local_qwen import LOCAL_MODEL_NAME, LocalScanCancelled, local_reader
from receipt_previews import PDF_RENDERER


_PIXELS = 1700
_MAX_PAGES = 12
_MAX_FILE_BYTES = 64 * 1024 * 1024
_MAX_IMAGE_PIXELS = 32_000_000
_PRINTED_PURCHASE_DATE = re.compile(
    r"^[ \t]*(?:purchase date|date of purchase|sale date|transaction date|date of transaction|date paid|"
    r"paid on|payment date|date of payment|receipt date|kaufdatum|zahlungsdatum|transaktionsdatum|"
    r"date d['’]achat|date de paiement|payé le|fecha de compra|fecha de pago|fecha de transacción|"
    r"data acquisto|data pagamento)(?=[ \t:\n-])[ \t]*[:\-]?[ \t]*(?:\n[ \t]*)?([^\n]+)$",
    re.IGNORECASE | re.MULTILINE,
)


def _pdf_images(path: Path) -> Iterator[Image.Image]:
    import pymupdf

    with pymupdf.open(path) as document:
        if document.needs_pass or not 1 <= len(document) <= _MAX_PAGES:
            raise RuntimeError(f"{path.name} must be an unlocked PDF with 1 to {_MAX_PAGES} pages.")
        for page in document:
            scale = min(3.0, _PIXELS / max(page.rect.width, page.rect.height))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            yield Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def _images(path: Path) -> Iterator[Image.Image]:
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise RuntimeError(f"{path.name} is too large for local scanning (limit: 64 MiB).")
    if path.suffix.lower() == ".pdf":
        pages = _pdf_images(path)
        try:
            # Release the PDF worker between pages, including while the model runs.
            while (image := PDF_RENDERER.submit(next, pages, None).result()) is not None:
                yield image
        finally:
            PDF_RENDERER.submit(pages.close).result()
        return
    try:
        with Image.open(path) as image:
            if image.width * image.height > _MAX_IMAGE_PIXELS:
                raise RuntimeError(f"{path.name} exceeds the 32 megapixel limit for local scanning.")
            is_primary_jpeg = image.format == "MPO" and path.suffix.lower() in {".jpg", ".jpeg"}
            if getattr(image, "n_frames", 1) != 1 and not is_primary_jpeg:
                raise RuntimeError(f"{path.name} has multiple frames. Export the receipt as a JPEG, PNG or PDF.")
            # Phone JPEGs can contain a secondary image; frame zero is the visible photo.
            if is_primary_jpeg:
                image.seek(0)
            image.thumbnail((_PIXELS, _PIXELS))
            yield ImageOps.exif_transpose(image).convert("RGB")
    except (UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise RuntimeError(f"Could not read {path.name} locally. Try a JPEG, PNG or PDF.") from exc


def _text(value: object) -> str:
    return value.strip()[:160] if isinstance(value, str) else ""


def _date(value: object) -> str:
    text = _text(value)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            return ""
    for fmt in ("%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def _read_printed_date(value: str) -> str:
    text = value.strip()
    if value := _date(text):
        return value

    match = re.fullmatch(r"(\d{1,2})([./-])(\d{1,2})\2(\d{2}|\d{4})", text)
    if not match:
        return ""
    first, separator, second, year = match.groups()
    a, b = int(first), int(second)
    # Dot dates are day-first; avoid guessing the order of ambiguous slash or dash dates.
    if separator == "." or a > 12:
        day, month = a, b
    elif b > 12:
        month, day = a, b
    elif a == b:
        month, day = a, b
    else:
        return ""
    full_year = int(year) if len(year) == 4 else 2000 + int(year)
    try:
        return date(full_year, month, day).isoformat()
    except ValueError:
        return ""


def _purchase_date_from_pdf(path: Path) -> str:
    import pymupdf

    with pymupdf.open(path) as document:
        dates = {
            _read_printed_date(text)
            for page in document for text in _PRINTED_PURCHASE_DATE.findall(page.get_text())
        }
    return _only(dates) or ""


def _currency(value: object) -> str:
    text = _text(value).upper()
    return text if re.fullmatch(r"[A-Z]{3}", text) else ""


def _amount(value: object) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not -10**12 < value < 10**12:
        return None
    return round(float(value), 2)


def _only(values: set):
    return next(iter(values)) if len(values) == 1 else None


def _merge_pages(pages: list[dict]) -> dict:
    merchants = {vendor.casefold(): vendor for page in pages if (vendor := _text(page.get("vendor")))}
    dates = {day for page in pages if (day := _date(page.get("receipt_date")))}
    totals = {
        (amount, _currency(page.get("currency")))
        for page in pages if (amount := _amount(page.get("total_amount"))) is not None
    }
    charge_pairs = {
        (amount, currency) for page in pages
        if (amount := _amount(page.get("card_charged_amount"))) is not None
        and (currency := _currency(page.get("card_charged_currency")))
    }
    total = _only({amount for amount, _ in totals})
    currency = _only({cur for _, cur in totals if cur}) if total is not None else None
    result = {
        "vendor": _only(set(merchants.values())) or "",
        "receipt_date": _only(dates) or "",
        "total_amount": total,
        "matched_amount": total,
        "currency": currency or "",
    }
    charge = _only(charge_pairs)
    if charge and currency and charge[1] != currency:
        result.update(card_charged_amount=charge[0], card_charged_currency=charge[1])
    missing = [label for key, label in (
        ("vendor", "merchant"), ("receipt_date", "purchase date"),
        ("total_amount", "total"), ("currency", "currency"),
    ) if result[key] is None or result[key] == ""]
    result["notes"] = (
        f"On-device Qwen scan: verify {', '.join(missing)} manually." if missing else
        "Scanned on this device with Qwen. Review the extracted fields before submitting."
    )
    return result


def _read_pages(
    path: Path, picture: Path, reader: Callable[[Path, Callable[[], bool]], dict],
    cancel_check: Callable[[], bool],
) -> list[dict]:
    pages = []
    for image in _images(path):
        if cancel_check():
            raise LocalScanCancelled()
        image.save(picture, quality=91)
        pages.append(reader(picture, cancel_check))
    return pages


def read_receipt_details_locally(
    path: Path | None, app_dir: Path, prompt: str, schema: dict, cancel_check: Callable[[], bool],
) -> list[dict]:
    reader = local_reader(app_dir, prompt=prompt, schema=schema)
    if path is None:
        return [reader(None, cancel_check)]
    with tempfile.TemporaryDirectory(prefix="expense-local-receipt-") as tmp:
        return _read_pages(path, Path(tmp) / "receipt.jpg", reader, cancel_check)


def analyze_receipts_locally(
    receipt_paths: list[str],
    app_dir: Path,
    *,
    on_status: Callable[[str], None],
    cancel_check: Callable[[], bool],
    on_each: Callable[[dict], None] | None = None,
) -> list[dict]:
    if not receipt_paths or cancel_check():
        return []
    reader = local_reader(app_dir)
    results: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="expense-local-receipt-") as tmp:
        picture = Path(tmp) / "receipt.jpg"
        for source in receipt_paths:
            if cancel_check():
                break
            path = Path(source)
            on_status(f"Scanning on this device with Qwen: {path.name}")
            try:
                pages = _read_pages(path, picture, reader, cancel_check)
                if path.suffix.lower() == ".pdf" and not any(_date(p.get("receipt_date")) for p in pages):
                    if cancel_check():
                        break
                    try:
                        day = PDF_RENDERER.submit(_purchase_date_from_pdf, path).result()
                    except (RuntimeError, ValueError):
                        on_status(f"REVIEW REQUIRED: Could not read the purchase date from {path.name}'s PDF text.")
                        day = ""
                    if day and pages:
                        pages.append({"receipt_date": day})
            except LocalScanCancelled:
                break
            if cancel_check():
                break
            parsed = {
                **_merge_pages(pages), "source_file": source, "analysis_source": "local",
                "analysis_model": LOCAL_MODEL_NAME,
            }
            results.append(parsed)
            if on_each:
                on_each(parsed)
    return results
