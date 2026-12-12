"""Use the on-device vision reader on photos and rendered PDF pages."""

from __future__ import annotations

import re
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from local_qwen import LOCAL_MODEL_NAME, RECEIPT_SCAN_PROMPT, RECEIPT_SCAN_SCHEMA, LocalScanCancelled, local_reader
from matching.receipt_dates import printed_purchase_date, read_printed_date
from receipt_previews import PDF_RENDERER


_PIXELS = 1700
_MAX_PAGES = 12
_MAX_FILE_BYTES = 64 * 1024 * 1024
_MAX_IMAGE_PIXELS = 32_000_000
_PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tiff", ".tif", ".webp"}
_CARD_LABEL = (
    r"(?:card (?:charge(?:d)?|payment)|(?:amount )?charged to (?:the |your )?card|"
    r"(?:paid|payment) (?:by|with) (?:credit |debit )?card|"
    r"pago con tarjeta|importe (?:cargado|cobrado) a (?:la )?tarjeta)"
)
_ACTUAL_CARD_LABEL = re.compile(_CARD_LABEL, re.IGNORECASE)
_PRINTED_MONEY = r"-?(?:\d{1,3}(?:[., ']\d{3})+|\d{1,12})(?:[.,]\d{1,2})?"
_PRINTED_CARD_CHARGE = re.compile(
    rf"^[ \t]*{_CARD_LABEL}[ \t]*:?[ \t]*(?:\n[ \t]*)?"
    rf"(?:([A-Z]{{3}})[ \t]*({_PRINTED_MONEY})|({_PRINTED_MONEY})[ \t]*([A-Z]{{3}}))[ \t]*$",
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


def _printed_card_charges(text: str) -> set[tuple[float, str]]:
    result: set[tuple[float, str]] = set()
    for prefix, first, second, suffix in _PRINTED_CARD_CHARGE.findall(text):
        token = first or second
        decimal = re.search(r"[.,]\d{1,2}$", token)
        integral = token[:decimal.start()] if decimal else token
        amount = re.sub(r"[., ']", "", integral) + ("." + decimal[0][1:] if decimal else "")
        if (value := _amount(float(amount))) is not None:
            result.add((value, (prefix or suffix).upper()))
    return result


def _pdf_receipt_text(path: Path) -> str:
    import pymupdf

    with pymupdf.open(path) as document:
        if document.needs_pass or not 1 <= len(document) <= _MAX_PAGES:
            raise RuntimeError("An unlocked PDF of up to 12 pages is required for date recovery.")
        return "\n\n".join(page.get_text() for page in document)


def _photo_text_on_macos(path: Path) -> str:
    from Foundation import NSURL
    from objc import autorelease_pool, error as ObjCError
    from Vision import VNImageRequestHandler, VNRecognizeTextRequest, VNRequestTextRecognitionLevelAccurate

    try:
        with Image.open(path) as image:
            if image.width * image.height > _MAX_IMAGE_PIXELS:
                raise ValueError("The receipt exceeds the image size limit for date recovery.")
        with autorelease_pool():
            request = VNRecognizeTextRequest.alloc().init()
            request.setRecognitionLevel_(VNRequestTextRecognitionLevelAccurate)
            request.setUsesLanguageCorrection_(False)
            if hasattr(request, "setAutomaticallyDetectsLanguage_"):
                request.setAutomaticallyDetectsLanguage_(True)
            handler = VNImageRequestHandler.alloc().initWithURL_options_(NSURL.fileURLWithPath_(str(path)), {})
            ok, _ = handler.performRequests_error_([request], None)
            if not ok:
                raise RuntimeError("macOS could not recognize text on this receipt.")
            return "\n".join(
                str(candidate.string())
                for observation in request.results() or ()
                if (candidates := observation.topCandidates_(1))
                and (candidate := candidates[0]).confidence() >= 0.5
            )
    except (Image.DecompressionBombError, ObjCError) as exc:
        raise RuntimeError("macOS could not recognize text on this receipt.") from exc


def supports_purchase_date_recovery(path: Path) -> bool:
    suffix = path.suffix.lower()
    return suffix == ".pdf" or (sys.platform == "darwin" and suffix in _PHOTO_EXTENSIONS)


def read_receipt_text(path: Path) -> str:
    """Read receipt text on-device; searchable PDFs do not require an OCR runtime."""
    if not supports_purchase_date_recovery(path):
        return ""
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError("The receipt exceeds the file size limit for date recovery.")
    if path.suffix.lower() == ".pdf":
        return PDF_RENDERER.submit(_pdf_receipt_text, path).result()
    return _photo_text_on_macos(path)


def purchase_date_from_receipt_text(path: Path, text: str) -> str:
    return printed_purchase_date(text, allow_timestamp=path.suffix.lower() != ".pdf") or ""


def recover_purchase_date(path: Path) -> str:
    """Read printed dates only; do not use file metadata or transaction dates."""
    return purchase_date_from_receipt_text(path, read_receipt_text(path))


def _currency(value: object) -> str:
    text = _text(value).upper()
    return text if re.fullmatch(r"[A-Z]{3}", text) else ""


def _amount(value: object) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not -10**12 < value < 10**12:
        return None
    return round(float(value), 2)


def _only(values: set):
    return next(iter(values)) if len(values) == 1 else None


def _scan_notes(result: dict) -> str:
    missing = [label for key, label in (
        ("vendor", "merchant"), ("receipt_date", "purchase date"),
        ("total_amount", "total"), ("currency", "currency"),
    ) if result.get(key) in (None, "")]
    if result.get("card_charge_conflict"):
        missing.append("conflicting card payments")
    return (
        f"On-device Qwen scan: verify {', '.join(missing)} manually." if missing else
        "Scanned on this device with Qwen. Review the extracted fields before submitting."
    )


def with_recovered_purchase_date(receipt: dict, day: str) -> dict:
    updated = {**receipt, "receipt_date": day}
    if receipt.get("notes") == _scan_notes(receipt):
        updated["notes"] = _scan_notes(updated)
    return updated


def _merge_pages(pages: list[dict]) -> dict:
    merchants = {vendor.casefold(): vendor for page in pages if (vendor := _text(page.get("vendor")))}
    dates = {day for page in pages if (day := read_printed_date(page.get("receipt_date")))}
    totals = {
        (amount, _currency(page.get("currency")))
        for page in pages if (amount := _amount(page.get("total_amount"))) is not None
    }
    charge_pairs = {
        (amount, currency) for page in pages
        if (amount := _amount(page.get("card_charged_amount"))) is not None
        and (currency := _currency(page.get("card_charged_currency")))
        and _ACTUAL_CARD_LABEL.fullmatch(_text(page.get("card_charge_label")).rstrip(":"))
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
    if charge:
        result.update(card_charged_amount=charge[0], card_charged_currency=charge[1], explicit_card_charge=True)
    elif len(charge_pairs) > 1:
        result["card_charge_conflict"] = True
    locations = {
        (city, _text(page.get("merchant_region")), _text(page.get("merchant_country")))
        for page in pages if (city := _text(page.get("merchant_city")))
    }
    if (place := _only(locations)) and (place[1] or place[2]):
        result["merchant_location"] = {
            key: value for key, value in zip(("city", "region", "country"), place) if value
        }
    result["notes"] = _scan_notes(result)
    return result


def _with_printed_facts(path: Path, result: dict, text: str) -> dict:
    if (day := printed_purchase_date(text, allow_timestamp=path.suffix.lower() != ".pdf")) is not None:
        result["receipt_date"] = day
    if charges := _printed_card_charges(text):
        result.pop("card_charged_amount", None)
        result.pop("card_charged_currency", None)
        result.pop("explicit_card_charge", None)
        if not result.get("card_charge_conflict") and (charge := _only(charges)):
            result.update(card_charged_amount=charge[0], card_charged_currency=charge[1], explicit_card_charge=True)
        else:
            result["card_charge_conflict"] = True
    result["notes"] = _scan_notes(result)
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


def reread_receipt_for_matching(
    path: Path, app_dir: Path, cancel_check: Callable[[], bool], *, receipt_text: str = "",
) -> dict:
    pages = read_receipt_details_locally(path, app_dir, RECEIPT_SCAN_PROMPT, RECEIPT_SCAN_SCHEMA, cancel_check)
    return _with_printed_facts(path, _merge_pages(pages), receipt_text)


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
            except LocalScanCancelled:
                break
            if cancel_check():
                break
            parsed = _merge_pages(pages)
            if supports_purchase_date_recovery(path):
                try:
                    _with_printed_facts(path, parsed, read_receipt_text(path))
                except (ImportError, OSError, RuntimeError, ValueError):
                    on_status(f"REVIEW REQUIRED: Could not verify the printed receipt fields in {path.name}.")
            if cancel_check():
                break
            parsed.update(source_file=source, analysis_source="local", analysis_model=LOCAL_MODEL_NAME)
            results.append(parsed)
            if on_each:
                on_each(parsed)
    return results
