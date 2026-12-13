"""Fetch offline photo orientation and Windows OCR data during setup. Never imported by the running app."""
import argparse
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


ORIENTATION = "https://huggingface.co/PaddlePaddle/PP-LCNet_x1_0_doc_ori_onnx/resolve/7330ab7039123e46af2dc03154b9969aa412c61d"
DIGEST = "af9a0a4f317ff0709ce752067807f819cb15d883f8ecad89f28df1c6ee2d9c92"


def fetch(root: Path, source: str, files: dict[str, str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for relative, expected in files.items():
        dest = root / Path(relative).name
        if dest.is_file() and sha256(dest.read_bytes()).hexdigest() == expected:
            continue
        with TemporaryDirectory(dir=root) as scratch:
            part = Path(scratch) / dest.name
            digest = sha256()
            with urlopen(f"{source}/{relative}", timeout=120) as response, part.open("wb") as out:
                while chunk := response.read(1024 * 1024):
                    out.write(chunk)
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                raise RuntimeError(f"Unexpected checksum for {dest.name}")
            part.replace(dest)


def prepare_cities(directory: Path) -> None:
    """Ship just the place names and administrative codes needed to validate a seller."""
    import csv
    from geonamescache import GeonamesCache

    places = GeonamesCache(min_city_population=5000)
    states = places.get_us_states()
    with (directory / "cities.csv").open("w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output)
        for city in places.get_cities().values():
            country, area = city["countrycode"], city["admin1code"]
            state = states.get(area, {}).get("name", "") if country == "US" else ""
            writer.writerow((city["name"], country, area, state))


def prepare(*, orientation_only: bool = False) -> None:
    directory = ROOT.parent / "orientation"
    fetch(directory, ORIENTATION, {"inference.onnx": DIGEST})
    fetch(directory, SOURCE, {"LICENSE": FILES["LICENSE"]})  # Standard Apache 2.0 license text
    prepare_cities(directory)
    (directory / "SOURCE.txt").write_text(
        f"PaddlePaddle PP-LCNet_x1_0_doc_ori_onnx, Apache 2.0\n{ORIENTATION}\n"
        "City names and subdivisions extracted from GeoNames via geonamescache 3.0.2.\n"
        "https://www.geonames.org/ - CC BY 4.0 https://creativecommons.org/licenses/by/4.0/\n",
        encoding="ascii",
    )
    if orientation_only:
        return
    fetch(ROOT, SOURCE, FILES)
    (ROOT / "SOURCE.txt").write_text(f"Tesseract tessdata_fast, Apache 2.0\n{SOURCE}\n", encoding="ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--orientation-only", action="store_true")
    prepare(orientation_only=parser.parse_args().orientation_only)
