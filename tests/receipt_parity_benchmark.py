"""Replay labeled synthetic receipts without using the app's saved receipt or transaction data.

Run with PYTHONPATH=. python tests/receipt_parity_benchmark.py --check to enforce
the local baseline. Add --openai with
an authorized OPENAI_API_KEY to send only these synthetic inputs to GPT-4.1 mini.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from browser_automation import analyze_receipts_with_llm
from expense_lines_cache import load_receipt_line_matches, save_analyses_snapshot, save_expense_lines_cache
from local_qwen import LOCAL_MODEL_NAME, local_qwen_installed, local_reader
from local_receipts import analyze_receipts_locally
from receipt_ai import DEFAULT_OPENAI_MODEL, ReceiptAIConfig
from receipt_matching import match_one_expense_line_to_receipts
from web.service import APP_DIR, ExpenseService


_DAY = "2026-03-19"
_FIXTURES = (
    ("ride", "Example Rides", "USD", 30, "Fare charged: USD 26.00\nTip charged: USD 4.00\nTotal: USD 30.00",
     {"card_payments": [
         {"amount": 26, "currency": "USD", "label": "Fare charged"},
         {"amount": 4, "currency": "USD", "label": "Tip charged"},
     ]}),
    ("cafe", "Demo Finch Cafe", "USD", 18.50,
     "Subtotal: USD 12.50\nTax: USD 2.00\nPre-tip amount: USD 14.50\nTip: USD 4.00\nFinal total: USD 18.50",
     {"pre_tip_amount": 14.50, "tip_amount": 4}),
    ("fx", "Example Marigold Inn", "EUR", 18, "Total: EUR 18.00\nCard charged: USD 20.25",
     {"card_charged_amount": 20.25, "card_charged_currency": "USD", "explicit_card_charge": True}),
    ("airport", "Demo Runway Noodles", "USD", 12, "Total: USD 12.00", {}),
)
_CASES = (
    ("fare", "Example Rides", _DAY, "26.00", "ride", ""),
    ("separate tip", "Example Rides", "2026-03-20", "4.00", "ride", ""),
    ("not a combined charge", "Example Rides", _DAY, "30.00", "", ""),
    ("final total after tip", "Demo Finch Cafe", "2026-03-20", "18.50", "cafe", ""),
    ("not the pre-tip amount", "Demo Finch Cafe", _DAY, "14.50", "", ""),
    ("stated foreign card charge", "Example Marigold Inn", "2026-03-24", "20.25", "fx", ""),
    ("unverified airport descriptor", "Synthetic Airport Billing", _DAY, "12.00", "", "airport"),
    ("no receipt", "Example Office Depot", _DAY, "87.32", "", ""),
)


def _fixtures(folder: Path) -> tuple[list[dict], list[dict]]:
    reference = []
    for key, vendor, currency, total, payment, facts in _FIXTURES:
        path = folder / f"{key}.png"
        image = Image.new("RGB", (1100, 1000), "white")
        ImageDraw.Draw(image).multiline_text(
            (35, 38), f"{vendor}\nPurchase date: March 19, 2026\n\n{payment}",
            font=ImageFont.load_default(size=48), spacing=35, fill="black",
        )
        image.save(path)
        reference.append({
            "source_file": str(folder / "reference" / path.name), "vendor": vendor, "receipt_date": _DAY,
            "currency": currency, "total_amount": total, "card_payments": [], **facts,
        })
    lines = [
        {"line_id": name, "merchant_name": vendor, "transaction_date": day, "amount": amount, "currency": "USD"}
        for name, vendor, day, amount, _, _ in _CASES
    ]
    return reference, lines


def _summarize(matches: dict[str, dict], seconds: float) -> dict:
    correct, incorrect, unlinked, missed = [], [], [], []
    high_errors, top_three = [], []
    used = {}
    duplicates = []
    for name, _, _, _, expected, review in _CASES:
        if name not in matches:
            missed.append(name)
            continue
        row = matches[name]
        linked = Path(str(row.get("best_receipt") or "")).stem
        candidates = {Path(path).stem for path in row.get("review_receipts", [])}
        choices = ([linked] if linked else []) + [Path(p).stem for p in row.get("review_receipts", [])]
        if expected and expected in choices[:3]:
            top_three.append(name)
        if linked:
            if linked != expected and row.get("confidence", 0) >= 0.85:
                high_errors.append(name)
            payment = row.get("receipt_payment", "")
            booked = used.setdefault(linked, set())
            if booked and (not payment or "" in booked or payment in booked):
                duplicates.append(name)
            booked.add(payment)
            (correct if linked == expected else incorrect).append(name)
        elif expected:
            missed.append(name)
        elif not review or review in candidates:
            unlinked.append(name)
        else:
            missed.append(name)
    return {"correct_links": correct, "wrong_links": incorrect, "correctly_unlinked": unlinked,
            "missed": missed, "wrong_high_confidence": high_errors, "duplicate_payments": duplicates,
            "expected_receipt_in_top_three": len(top_three), "expected_links": sum(bool(case[4]) for case in _CASES),
            "seconds": round(seconds, 2)}


def _benchmark(ai: ReceiptAIConfig, folder: Path, model_dir: Path) -> dict:
    reference, lines = _fixtures(folder)
    start = time.perf_counter()
    scored = {
        line["line_id"]: match_one_expense_line_to_receipts(
            ai=ai, line=line, analyses=reference, transactions=lines, app_dir=model_dir,
        )
        for line in lines
    }
    ranking = _summarize(scored, time.perf_counter() - start)
    paths = [str(folder / f"{key}.png") for key, *_ in _FIXTURES]
    started = time.perf_counter()
    if ai.mode == "local":
        scans = analyze_receipts_locally(paths, model_dir, on_status=lambda _: None, cancel_check=lambda: False)
    else:
        scans = analyze_receipts_with_llm(paths, ai.model, ai.api_key)
    scan_seconds = time.perf_counter() - started

    def installed_reader(_app_dir, *, prompt, schema):
        return local_reader(model_dir, prompt=prompt, schema=schema)

    data = folder / "data"
    save_expense_lines_cache(data, lines)
    save_analyses_snapshot(data, scans)
    with patch("local_qwen.local_reader", side_effect=installed_reader), patch(
        "local_receipts.local_reader", side_effect=installed_reader,
    ):
        service = ExpenseService(data)
        outcome = service.run_full_matching_pipeline(ai=ai)
    if outcome.get("error"):
        raise RuntimeError(outcome["error"])
    saved = load_receipt_line_matches(data)
    workflow = _summarize(saved, time.perf_counter() - started)
    rows = service.get_transactions()
    # A review-only match is visible in the report but must remain unapproved.
    # Check the independently labeled file, not whatever the raw matcher chose.
    report_targets = {name: target or review for name, _, _, _, target, review in _CASES}
    report_errors = [
        row.line_id for row in rows
        if row.approved or row.receipt_unavailable
        or Path(row.matched_receipt or "").stem != report_targets.get(row.line_id)
    ]
    if sorted(row.line_id for row in rows) != sorted(line["line_id"] for line in lines):
        report_errors.append("transaction list")
    by_name = {Path(r["source_file"]).name: r for r in scans}
    exact = {
        field: sum(by_name.get(Path(r["source_file"]).name, {}).get(field) == r[field] for r in reference)
        for field in ("vendor", "receipt_date", "currency", "total_amount")
    }
    return {"same_extracted_evidence": ranking, "image_to_match": workflow, "scan_seconds": round(scan_seconds, 2),
            "report_errors": report_errors, "documents": len(reference), "completed_scans": len(scans), "fields_exact": exact}


def require_baseline(result: dict) -> None:
    """Fail on any changed decision, even if aggregate accuracy is unchanged."""
    expected = sorted(label for label, *_, target, review in _CASES if target)
    negatives = sorted(label for label, *_, target, review in _CASES if not target)
    for stage in ("same_extracted_evidence", "image_to_match"):
        score = result[stage]
        if (sorted(score["correct_links"]) != expected or sorted(score["correctly_unlinked"]) != negatives
                or score["duplicate_payments"] or score["missed"] or score["wrong_links"]):
            raise RuntimeError(f"Receipt links regressed in {stage}: {score}")
    if result["report_errors"]:
        raise RuntimeError(f"Matching and report results differ: {result['report_errors']}")
    count = len(_FIXTURES)
    if result["completed_scans"] != count or any(
        result["fields_exact"][key] != count for key in ("vendor", "receipt_date", "currency", "total_amount")
    ):
        raise RuntimeError(f"Receipt extraction regressed: {result['fields_exact']}")


def check_local_benchmark(folder: Path, model_dir: Path) -> dict:
    with patch("socket.socket.connect", side_effect=AssertionError("Qwen benchmark must stay offline")):
        return _benchmark(ReceiptAIConfig(LOCAL_MODEL_NAME, "", mode="local"), folder, model_dir)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=APP_DIR, help="App data directory containing the Qwen runtime.")
    parser.add_argument("--check", action="store_true", help="Fail on any local baseline regression.")
    parser.add_argument("--openai", action="store_true", help="Also test GPT-4.1 mini with synthetic data.")
    args = parser.parse_args()
    key = os.environ.get("OPENAI_API_KEY", "").strip() if args.openai else ""
    if args.openai and not key:
        parser.error("--openai requires OPENAI_API_KEY; saved credentials are not read.")
    if not local_qwen_installed(args.model_dir):
        parser.error("The Qwen runtime must already be installed in --model-dir.")
    with tempfile.TemporaryDirectory(prefix="receipt-parity-benchmark-") as temp:
        folder = Path(temp)
        qwen = folder / "qwen"
        qwen.mkdir()
        results = {"Qwen 2B": check_local_benchmark(qwen, args.model_dir)}
        if args.openai:
            cloud = folder / "openai"
            cloud.mkdir()
            results["GPT-4.1 mini"] = _benchmark(ReceiptAIConfig(DEFAULT_OPENAI_MODEL, key), cloud, args.model_dir)
        print(json.dumps(results, indent=2))
        if args.check:
            require_baseline(results["Qwen 2B"])


if __name__ == "__main__":
    main()
