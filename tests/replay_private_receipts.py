"""Optional offline acceptance test. Never add its manifest or inputs to the repository."""
import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from expense_lines_cache import (
    load_analyses_snapshot, load_approved_matches, load_receipt_line_matches, save_expense_lines_cache,
)
from local_qwen import local_qwen_installed, local_reader
from matching.payments import separate_card_payments
from receipt_ai import ReceiptAIConfig, receipt_scan_conflicts
from web.service import ExpenseService


def outside_repo(path):
    path = path.resolve(strict=True)
    if path.is_relative_to(REPO) or not path.is_file():
        raise ValueError("Private files must live outside the checkout")
    return path


def replay(manifest, model_dir):
    if os.getenv("CI") or os.getenv("GITHUB_ACTIONS"):
        raise RuntimeError("Private test inputs are for local use only")
    if not local_qwen_installed(model_dir):
        raise ValueError("Install the local reader before replay")
    batch = json.loads(outside_repo(manifest).read_text(encoding="utf-8"))
    receipts, labels = batch["receipts"], batch["lines"]
    lines = [
        dict(line_id=key, merchant_name=line["merchant"], transaction_date=line["date"],
             amount=line["amount"], currency=line["currency"])
        for key, line in labels.items()
    ]
    if not receipts or not lines or not any(line["expect"] for line in labels.values()):
        raise ValueError("Empty acceptance set")

    def installed_reader(_app_dir, **kwargs):
        return local_reader(model_dir, **kwargs)

    with (
        TemporaryDirectory(prefix="receipt-replay-") as tmp,
        patch("socket.socket.connect", side_effect=RuntimeError("Offline test")),
        patch("browser_automation.build_openai_client", side_effect=RuntimeError("Offline test")),
        patch("local_receipts.local_reader", side_effect=installed_reader),
        patch("local_qwen.local_reader", side_effect=installed_reader),
    ):
        root = Path(tmp)
        service = ExpenseService(root)
        ai = ReceiptAIConfig("", "", mode="local")
        save_expense_lines_cache(root, lines)
        files = {}
        for key, doc in receipts.items():
            for name in doc["files"]:
                path = outside_repo(manifest.parent / name)
                # Preserve the basename so date and merchant hints are exercised locally.
                source = service.import_uploaded_content(path.name, path.read_bytes())
                if not source:
                    raise RuntimeError("Import failed")
                files[source] = key
        scans = service.rescan_receipts(list(files), lambda _: None, ai=ai)
        results = load_analyses_snapshot(root)
        if (scans.get("rescanned") != len(files) or len(results) != len(files)
                or {row["source_file"] for row in results} != set(files) or set(files.values()) != set(receipts)):
            raise RuntimeError("Incomplete scan")
        bad = set()
        positions = {key: index for index, key in enumerate(receipts, 1)}
        for row in results:
            key = files[row["source_file"]]
            label = receipts[key]
            actual = (row.get("vendor"), row.get("receipt_date"), row.get("currency"), row.get("total_amount"))
            expected = (label["vendor"], label["date"], label["currency"], label["total"])
            payments = sorted((p.currency, float(p.amount)) for p in separate_card_payments(row))
            fields = [name for name, a, b in zip(("seller", "date", "currency", "total"), actual, expected) if a != b]
            if payments != sorted((label["currency"], n) for n in label.get("payments", [])):
                fields.append("payments")
            fields.extend(receipt_scan_conflicts(row))
            if fields:
                print(f"Document {positions[key]} failed on {', '.join(fields)}.")
                bad.add(key)
        result = service.run_full_matching_pipeline(ai=ai)
        rows = service.get_transactions()
        if (result.get("error") or result.get("cancelled") or load_approved_matches(root)
                or len(rows) != len(labels) or {r.line_id for r in rows} != set(labels)):
            raise RuntimeError("Incomplete report or unexpected approval")
        saved = load_receipt_line_matches(root)
        used = {}
        wrong = missed = linked = 0
        for row in rows:
            expected = labels[row.line_id]["expect"]
            if row.matched_receipt:
                linked += 1
                options = expected if isinstance(expected, list) else [expected]
                doc = files[row.matched_receipt]
                payment = saved[row.line_id].get("receipt_payment", "")
                prior = used.setdefault(receipts[doc].get("purchase", doc), set())
                if (row.receipt_unavailable or doc not in options
                        or (prior and (not payment or "" in prior or payment in prior))):
                    wrong += 1
                prior.add(payment)
            elif expected:
                missed += 1
        print(f"{len(files)} files, {len(receipts)-len(bad)}/{len(receipts)} distinct documents exact, "
              f"{len(rows)} transactions, {linked} linked, {wrong} wrong, {missed} missed.")
        return int(bool(bad or wrong or missed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--model-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        sys.exit(replay(args.manifest, args.model_dir))
    except Exception as error:
        sys.exit(f"Replay stopped ({type(error).__name__}). Check the local model, manifest and source files.")
