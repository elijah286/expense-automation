"""Small list previews, separate from receipt analysis and the full-size viewer."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

from receipt_orientation import rotate

register_heif_opener(thumbnails=False)


# PyMuPDF calls from both previews and local scans stay on one thread.
PDF_RENDERER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="receipt-pdf")
IMAGE_THUMBNAIL_RENDERER = ThreadPoolExecutor(max_workers=2, thread_name_prefix="receipt-thumbnail")
_THUMBNAIL_PIXELS = 256


def converted_photo(path: Path, *, turns: int = 0) -> bytes:
    """One bounded, upright image for clients that cannot decode HEIC or TIFF."""
    with Image.open(path) as image:
        primary = image.format == "MPO" and path.suffix.lower() in {".jpg", ".jpeg"}
        if image.width * image.height > 32_000_000 or (getattr(image, "n_frames", 1) != 1 and not primary):
            raise ValueError("Use a single image of at most 32 megapixels.")
        upright = ImageOps.exif_transpose(image).convert("RGB")
        upright.thumbnail((3200, 3200))
        upright = rotate(upright, turns)
        upright.info.clear()
        with BytesIO() as buffer:
            upright.save(buffer, format="JPEG", quality=95)
            return buffer.getvalue()


def image_thumbnail(path: Path) -> bytes:
    if not path.is_file():
        raise FileNotFoundError(path)
    with Image.open(path) as image:
        image.thumbnail((_THUMBNAIL_PIXELS, _THUMBNAIL_PIXELS))
        preview = ImageOps.exif_transpose(image).convert("RGBA")
        with BytesIO() as buffer:
            preview.save(buffer, format="PNG", compress_level=3)
            return buffer.getvalue()


def pdf_thumbnail(path: Path, compact: bool) -> bytes:
    import pymupdf

    if not path.is_file():
        raise FileNotFoundError(path)
    with pymupdf.open(path) as document:
        page = document[0]
        if compact:
            scale = min(1.0, _THUMBNAIL_PIXELS / max(page.rect.width, page.rect.height))
            return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale)).tobytes("png")
        return page.get_pixmap(dpi=72).tobytes("png")
