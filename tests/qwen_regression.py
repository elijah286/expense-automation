"""Release gate for the real pinned model. Only generated receipts are read."""

import argparse
import os
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import local_qwen as qwen
from local_receipts import analyze_receipts_locally, reread_receipt_for_matching
from matching.pipeline import match_transactions_to_receipts


def check_model(app_dir: Path, root: Path) -> None:
    if not qwen.local_qwen_installed(app_dir):
        raise RuntimeError("Release check requires installed Qwen weights and runtime.")
    path = root / "market.png"
    image = Image.new("RGB", (640, 1280), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=32)
    for y, text in (
        (50, "SAMPLE MARKET"), (120, "Purchase Date: 2026-03-19"),
        (525, "Notebook                 USD 12.50"),
        (610, "Pen                      USD 3.00"),
        (690, "Pen                      USD 3.00"),
        (900, "TOTAL USD 18.50"),
    ):
        draw.text((30, y), text, font=font, fill="black")
    image.save(path)
    messages = []

    def status(message):
        messages.append(message)
        print(message, flush=True)

    def cancelled():
        return False

    receipt, = analyze_receipts_locally([str(path)], app_dir, on_status=status, cancel_check=cancelled)
    if (receipt.get("total_amount"), receipt.get("currency"), receipt.get("receipt_date")) != (18.5, "USD", "2026-03-19"):
        raise RuntimeError(f"Unexpected synthetic payment fields: {receipt}")
    if receipt.get("items_incomplete") or not receipt.get("purchased_items"):
        raise RuntimeError(f"Itemized scan lost the purchase list: {receipt}")
    # A successful scan must produce usable payment evidence on each native platform.
    charge = dict(line_id="paid", merchant_name="Sample Market", transaction_date="2026-03-19",
                  currency="USD", amount="18.50")
    rows = match_transactions_to_receipts(
        [charge, dict(charge, line_id="item", amount="12.50")], [receipt],
    )
    if (len(rows) != 2 or {row["transaction_id"]: row["receipt_id"] for row in rows}
            != {"paid": str(path), "item": None}):
        raise RuntimeError("The scanned payment must match once and the item price must stay unlinked.")
    for region in ("header", "payment"):
        view = reread_receipt_for_matching(path, app_dir, cancelled, region=region, on_status=status)
        if region == "header" and "sample market" not in view.get("vendor", "").casefold():
            raise RuntimeError(f"Seller missing from header: {view}")
        if region == "payment" and (view["total_amount"], view["currency"]) != (18.5, "USD"):
            raise RuntimeError(f"Payment crop changed the charge: {view}")
        if view.get("items_incomplete") or view.get("purchased_items"):
            raise RuntimeError("Matching attempted item extraction.")
    if any(m.startswith(qwen.LOCAL_WARNING_PREFIX) or "repeated output" in m for m in messages):
        raise RuntimeError("Unexpected local warning or repetition on the synthetic receipt.")

    # A different layout and amount prevent a constant answer from passing.
    # Exercise a real one-field generation even when the full scan is perfect.
    slip = root / "repair.png"
    image = Image.new("RGB", (880, 480), "white")
    ImageDraw.Draw(image).multiline_text(
        (32, 32), "RIVER REPAIRS\nPurchase Date: 2026-04-09\nTOTAL USD 47.25",
        font=ImageFont.load_default(size=48), fill="black", spacing=28,
    )
    image.save(slip)
    saved = dict.fromkeys(qwen.RECEIPT_SCAN_SCHEMA["properties"])
    saved.update(vendor="RIVER REPAIRS", currency="USD", receipt_date="2026-04-09",
                 card_payments=[], purchased_items=[], purchase_facts=[])
    del saved["total_amount"]
    recovered = qwen._recover_fields(
        qwen._pack_dir(app_dir), slip, cancelled, qwen.RECEIPT_SCAN_SCHEMA, qwen._IncompleteAnswer(fields=saved),
    )
    if recovered["total_amount"] != 47.25 or any(recovered[k] != value for k, value in saved.items()):
        raise RuntimeError("Field recovery lost or replaced receipt evidence.")
    print("Qwen passed itemization, matching crops and isolated total recovery.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--model-dir", type=Path, help="Existing app directory containing local-models")
    source.add_argument("--install", action="store_true", help="Install verified weights in a temporary directory")
    parser.add_argument("--benchmark", action="store_true", help="Also enforce the multi-image matching baseline")
    parser.add_argument("--hosted-macos", action="store_true", help="Allow slower inference on hosted macOS CI")
    args = parser.parse_args()
    if args.hosted_macos and (sys.platform != "darwin" or os.environ.get("GITHUB_ACTIONS") != "true"):
        parser.error("--hosted-macos is only for GitHub Actions on macOS")
    deadline = patch.object(qwen, "_SCAN_TIMEOUT", 420) if args.hosted_macos else nullcontext()
    with deadline, tempfile.TemporaryDirectory(prefix="qwen-release-") as directory:
        root = Path(directory)
        if args.install:
            qwen.install_local_qwen(root, on_status=print)
        check_model(args.model_dir or root, root)
        if args.benchmark:
            from receipt_parity_benchmark import check_local_benchmark, require_baseline

            folder = root / "benchmark"
            folder.mkdir()
            result = check_local_benchmark(folder, args.model_dir or root)
            print(result, flush=True)
            require_baseline(result)
