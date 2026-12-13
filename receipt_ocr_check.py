"""Exercise the packaged scanner with no app state, model weights or credentials."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageFont

from local_receipts import PDF_RENDERER, verify_scanned_receipt
from receipt_orientation import MODEL, document_turns, rotate


def _mixed_pdf(path: Path, photo: Path) -> None:
    import pymupdf

    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((55, 60), "Merchant: River Cafe")
        page = pdf.new_page(width=525, height=225)
        page.insert_image(page.rect, stream=photo.read_bytes())
        pdf.save(path)


def check_orientation() -> None:
    """Exercise the bundled inference engine, its labels and offline place data."""
    from matching.receipt_place import transcribed_territory

    page = Image.new("RGB", (810, 1220), "white")
    ImageDraw.Draw(page).multiline_text(
        (45, 75), "Market Square Cafe\n" + "Breakfast and coffee      12.50\n" * 14 + "Amount paid     175.00",
        font=ImageFont.load_default(size=42), fill="black", spacing=20,
    )
    for turns in range(4):
        if document_turns(rotate(page, turns)) != -turns % 4:
            raise RuntimeError("Offline receipt orientation check failed")
    if transcribed_territory({"city": "Portland", "region": "OR"}, "Books", "") != "US":
        raise RuntimeError("Offline receipt city index check failed")


def check_ocr() -> None:
    if getattr(sys, "frozen", False) or MODEL.exists():
        check_orientation()
    with TemporaryDirectory(prefix="expense-ocr-") as directory:
        photo = Path(directory) / "test receipt.png"
        pdf = photo.with_suffix(".pdf")
        image = Image.new("RGB", (1050, 450), "white")
        ImageDraw.Draw(image).multiline_text(
            (35, 40), "Purchase date: 2026-03-19\nTOTAL USD 18.50",
            font=ImageFont.load_default(size=52), fill="black", spacing=22,
        )
        image.save(photo)
        PDF_RENDERER.submit(_mixed_pdf, pdf, photo).result()
        for path in (photo, pdf):
            result = verify_scanned_receipt(path, {"receipt_date": ""}, lambda _: None)
            if (result["receipt_date"], result.get("total_amount"), result.get("currency")) != ("2026-03-19", 18.5, "USD"):
                raise RuntimeError(f"Printed facts missing from {path.suffix} test")
            if path == pdf and result.get("vendor") != "River Cafe":
                raise RuntimeError("Missing PDF text layer")
