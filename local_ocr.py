"""Install and load the optional, CPU-only receipt OCR weights."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from rapidocr import RapidOCR


_BASE_URL = "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.8.0/onnx/PP-OCRv4"


@dataclass(frozen=True)
class _Weight:
    path: str
    size: int
    sha256: str

    @property
    def filename(self) -> str:
        return self.path.split("/")[-1]


# RapidOCR v3.8.0's published checksums. The classifier is published as _mobile at this tag.
_WEIGHTS = {
    "Det": _Weight("det/ch_PP-OCRv4_det_mobile.onnx", 4745517,
                   "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9"),
    "Cls": _Weight("cls/ch_ppocr_mobile_v2.0_cls_mobile.onnx", 585532,
                   "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c"),
    "Rec": _Weight("rec/latin_PP-OCRv3_rec_mobile.onnx", 8978191,
                   "e9d7a33667e8aaa702862975186adf2012e3f390cc0f9422865957125f8071cf"),
}
LOCAL_OCR_DOWNLOAD_MB = (sum(weight.size for weight in _WEIGHTS.values()) + 999_999) // 1_000_000
_install_lock = threading.Lock()


def _pack_dir(app_dir: Path) -> Path:
    return app_dir / "local-ocr" / "rapidocr-3.8-latin"


def local_ocr_installed(app_dir: Path) -> bool:
    folder = _pack_dir(app_dir)
    return all((folder / weight.filename).is_file() for weight in _WEIGHTS.values())


def load_local_ocr(app_dir: Path) -> RapidOCR:
    if not local_ocr_installed(app_dir):
        raise RuntimeError("Install the local OCR pack in Settings to scan photos or image-only PDFs.")
    return _load_engine(_pack_dir(app_dir))


def _load_engine(folder: Path) -> RapidOCR:
    for weight in _WEIGHTS.values():
        path = folder / weight.filename
        if path.stat().st_size != weight.size or hashlib.sha256(path.read_bytes()).hexdigest() != weight.sha256:
            raise RuntimeError("The local OCR pack is damaged. Repair it in Settings before scanning.")
    try:
        from rapidocr import LangRec, RapidOCR
    except (ImportError, OSError) as exc:
        raise RuntimeError("Could not load the bundled OCR runtime. Reinstall Expense Automator.") from exc

    return RapidOCR(params={
        "Global.model_root_dir": str(folder),
        "Global.log_level": "warning",
        "EngineConfig.onnxruntime.intra_op_num_threads": min(2, os.cpu_count() or 1),
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        "Det.limit_type": "max",
        "Det.limit_side_len": 1280,
        "Cls.cls_batch_num": 3,
        "Rec.lang_type": LangRec.LATIN,
        "Rec.rec_batch_num": 3,
        **{f"{stage}.model_path": str(folder / weight.filename) for stage, weight in _WEIGHTS.items()},
    })


def _download_weight(client: httpx.Client, weight: _Weight, target: Path) -> None:
    with client.stream("GET", f"{_BASE_URL}/{weight.path}") as response:
        response.raise_for_status()
        with target.open("wb") as file:
            digest = hashlib.sha256()
            size = 0
            for chunk in response.iter_bytes(chunk_size=65536):
                size += len(chunk)
                if size > weight.size:
                    raise RuntimeError("The OCR download was larger than expected.")
                digest.update(chunk)
                file.write(chunk)
    if size != weight.size or digest.hexdigest() != weight.sha256:
        raise RuntimeError("The OCR download did not pass its integrity check.")


def install_local_ocr(app_dir: Path, on_status: Callable[[str], None] | None = None) -> float:
    """Fetch only pinned model weights, test them locally, and return the test scan time."""
    from PIL import Image, ImageDraw, ImageFont

    folder = _pack_dir(app_dir)
    with _install_lock:
        folder.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(folder.parent).free < sum(weight.size for weight in _WEIGHTS.values()):
            raise RuntimeError("Free some disk space before installing local OCR.")
        with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".download-") as temp:
            staging = Path(temp)
            if on_status:
                on_status("Downloading local OCR weights (no receipt data is sent).")
            try:
                with httpx.Client(timeout=30, follow_redirects=True) as client:
                    for weight in _WEIGHTS.values():
                        _download_weight(client, weight, staging / weight.filename)
            except httpx.HTTPError as exc:
                raise RuntimeError("Could not download the local OCR pack. Check your connection and try again.") from exc

            if on_status:
                on_status("Running a local OCR compatibility check.")
            image = Image.new("RGB", (880, 480), "white")
            ImageDraw.Draw(image).multiline_text(
                (32, 32), "SAMPLE MARKET\n2026-03-19\nTOTAL USD 18.50",
                font=ImageFont.load_default(size=48), fill="black", spacing=28,
            )
            clock = perf_counter()
            engine = _load_engine(staging)
            result = engine(image)
            elapsed = perf_counter() - clock
            text = " ".join(result.txts or ()).upper()
            if "TOTAL" not in text or "18.50" not in text:
                raise RuntimeError("The OCR pack could not read the built-in test receipt on this computer.")

            folder.mkdir(exist_ok=True)
            for weight in _WEIGHTS.values():
                (staging / weight.filename).replace(folder / weight.filename)
    return elapsed
