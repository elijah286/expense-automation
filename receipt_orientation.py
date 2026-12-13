"""Offline document orientation. All turns are clockwise relative to EXIF display."""
from __future__ import annotations

from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from threading import Lock
import sys

from PIL import Image, ImageOps

MODEL = (Path(sys._MEIPASS) if getattr(sys, "frozen", False) else
         Path(__file__).resolve().parent / "packaging" / "build") / "orientation" / "inference.onnx"
_LOCK = Lock()
_TURNS = (None, Image.Transpose.ROTATE_270, Image.Transpose.ROTATE_180, Image.Transpose.ROTATE_90)


def _blur_direction(image: Image.Image) -> float | None:
    """Estimate directional camera shake from the weaker axis of central text edges."""
    if min(image.size) < 1200:
        return None
    import cv2
    import numpy as np

    width, height = image.size
    patch = image.crop((width // 3, height // 6, width * 2 // 3, height * 5 // 6))
    gray = np.asarray(patch.convert("L"))
    dx = cv2.Sobel(gray, cv2.CV_32F, 1, 0)
    dy = cv2.Sobel(gray, cv2.CV_32F, 0, 1)
    cross = np.mean(dx * dy)
    values, axes = np.linalg.eigh([[np.mean(dx * dx), cross], [cross, np.mean(dy * dy)]])
    if values[1] < 2 * max(1, values[0]) or np.sqrt(values.mean()) > 40:
        return None
    angle = np.arctan2(axes[1, 0], axes[0, 0])
    return round(float(angle) / (np.pi / 8)) * (np.pi / 8)


def sharpened_bands(image: Image.Image) -> Iterator[Image.Image]:
    """Bounded Wiener filtering for a failed date read. Never change the display or original."""
    angle = _blur_direction(image)
    if angle is None:
        return
    import numpy as np

    w, h = image.size
    for top, bottom in ((.08, .46), (.55, .92)):
        band = image.crop((w * .20, h * top, w * .80, h * bottom))
        # Different blur lengths and scales must agree before accepting a date.
        for size, fraction in ((1536, .016), (1152, .020)):
            view = band.copy()
            view.thumbnail((size, size))
            gray = np.asarray(view.convert("L"), dtype=np.float32)
            fx = np.fft.rfftfreq(view.width) * np.cos(angle)
            fy = np.fft.fftfreq(view.height)[:, None] * np.sin(angle)
            response = np.sinc((fx + fy) * view.width * fraction)
            spectrum = np.fft.rfft2(gray) * (response / (response * response + .03))
            restored = np.fft.irfft2(spectrum, s=gray.shape)
            yield Image.fromarray(np.clip(restored, 0, 255).astype("uint8"))


def payment_stamp_views(image: Image.Image) -> Iterator[Image.Image]:
    """Re-read the right-hand payment column of a blurry, upright thermal slip."""
    if min(image.size) < 1200:
        return
    import cv2
    import numpy as np

    w, h = image.size
    column = image.crop((int(w * .38), int(h * .53), int(w * .77), int(h * .94)))
    column.thumbnail((1600, 2000))
    gray = np.asarray(column.convert("L"))

    def view(pixels, sx, sy, scale):
        # Smooth JPEG ringing and compress tall, vertically smeared digits.
        clean = cv2.GaussianBlur(pixels, (0, 0), sx, sigmaY=sy)
        return Image.fromarray(cv2.resize(clean, None, fx=scale, fy=scale * .72, interpolation=cv2.INTER_AREA))

    yield view(gray, 2.5, 2.5, .8)
    yield view(gray, 4, .6, .8)

    # Estimate the tilt by finding the orientation that concentrates the ink
    # into horizontal lines. Try two nearby rotations to allow for perspective.
    small = cv2.resize(gray, None, fx=.33, fy=.33, interpolation=cv2.INTER_AREA)
    ink = cv2.adaptiveThreshold(small, 1, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 39, 20)

    def turn(pixels, angle, flags):
        height, width = pixels.shape
        matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1)
        return cv2.warpAffine(pixels, matrix, (width, height), flags=flags, borderMode=cv2.BORDER_REPLICATE)

    def alignment(angle):
        lines = turn(ink, angle, cv2.INTER_NEAREST).sum(axis=1, dtype=float)
        return np.sum(np.diff(lines) ** 2)

    angle = max(range(-15, 16), key=alignment)
    if abs(angle) >= 3:
        yield view(turn(gray, angle, cv2.INTER_LINEAR), 3, 1, .55)
        yield view(turn(gray, int(round(angle * .8)), cv2.INTER_LINEAR), 3, 1, .8)


def rotate(image: Image.Image, turns: int) -> Image.Image:
    transform = _TURNS[turns % 4]
    return image if transform is None else image.transpose(transform)


@lru_cache(maxsize=1)
def _network():
    import cv2
    import numpy as np

    # Read bytes to support Unicode installation paths on Windows.
    return cv2.dnn.readNetFromONNX(np.frombuffer(MODEL.read_bytes(), dtype=np.uint8))


def document_turns(image: Image.Image) -> int:
    """Vote across scales so a thin slip isn't overwhelmed by the table behind it."""
    if min(image.size) < 96 or not MODEL.is_file():
        return 0
    import numpy as np

    scores = np.zeros(4)
    with _LOCK:  # OpenCV's setInput and forward share mutable network state.
        for index, scale in enumerate((0.44, 0.60, 0.875, 0.20, 0.24, 0.30)):
            if index == 3:
                if scores.max() > .58 * scores.sum() or not scores.sum():
                    break
                # Retry at text scale if the paper is a thin strip across the frame.
                scores.fill(0)
            side = int(min(image.size) * scale)
            left, top = (image.width - side) // 2, (image.height - side) // 2
            tile = image.resize((224, 224), Image.Resampling.BILINEAR, box=(left, top, left + side, top + side))
            rgb = np.asarray(tile.convert("RGB"), dtype=np.float32) / 255
            if rgb.std(axis=(0, 1)).max() < .025:
                continue
            net = _network()
            pixels = ((rgb - [.485, .456, .406]) / [.229, .224, .225]).astype("float32")
            # The classifier predicts the printed orientation, not the correction.
            # Inverse-map a second, inverted view to damp 0/180 degree bias.
            for k in (0, 2):
                net.setInput(np.rot90(pixels, k).transpose(2, 0, 1)[None].copy())
                scores += np.roll(net.forward().ravel(), k)
    best = int(scores.argmax())
    return (-best) % 4 if scores[best] > .58 * scores.sum() else 0


@lru_cache(maxsize=512)
def _photo_turns(path: Path, signature: tuple[int, int, int]) -> int:
    with Image.open(path) as image:
        if image.width * image.height > 32_000_000:
            return 0
        image.thumbnail((1200, 1200))
        return document_turns(ImageOps.exif_transpose(image))


def photo_turns(path: Path) -> int:
    """Cache only the decision, invalidating it when the original changes."""
    if path.suffix.lower() == ".pdf":
        return 0
    try:
        stat = path.stat()
        return _photo_turns(path, (stat.st_ino, stat.st_size, stat.st_mtime_ns))
    except (OSError, ValueError, Image.DecompressionBombError):
        return 0
