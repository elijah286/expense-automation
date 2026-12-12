"""Fetch the Windows OCR data during setup. Never imported by the running app."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent / "build" / "tessdata"
SOURCE = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/87416418657359cb625c412a48b6e1d6d41c29bd"
FILES = {
    "script/Latin.traineddata": "6dbdaf8ecc6c40f025c2648bf3b3f3fbffe073e1fd2df2047fde2e2b2f020d53",
    "LICENSE": "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
}


def prepare() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    for relative, expected in FILES.items():
        dest = ROOT / Path(relative).name
        if dest.is_file() and sha256(dest.read_bytes()).hexdigest() == expected:
            continue
        with TemporaryDirectory(dir=ROOT) as scratch:
            part = Path(scratch) / dest.name
            digest = sha256()
            with urlopen(f"{SOURCE}/{relative}", timeout=120) as response, part.open("wb") as out:
                while chunk := response.read(1024 * 1024):
                    out.write(chunk)
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                raise RuntimeError(f"Unexpected checksum for {dest.name}")
            part.replace(dest)
    (ROOT / "SOURCE.txt").write_text(f"Tesseract tessdata_fast, Apache 2.0\n{SOURCE}\n", encoding="ascii")


if __name__ == "__main__":
    prepare()
