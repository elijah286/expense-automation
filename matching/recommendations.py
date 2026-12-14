"""Rank unresolved receipts without treating a review score as permission to attach."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from classification.service import expense_family, vendor_expense_type
from matching.money import parse_amount
from matching.payments import payment_is_reserved, receipt_reservations, verified_pair_keys
from matching.pipeline import (
    DEFAULT_DATE_WINDOW_DAYS, _possible_split_groups, _to_date, _txn_currency,
    has_card_payment_evidence, merchant_name_similarity, receipt_match_evidence, seller_identity,
)
from matching.receipt_place import compatible_symbol, literal_currency
from matching.receipt_dates import shows_cancellation


def review_payment(line: dict, scan: dict, match: dict, *, alternatives: tuple[dict, ...] = ()) -> tuple[str, str]:
    """Return the payment key and any reason this suggestion needs individual review."""
    if scan.get("transaction_canceled") or shows_cancellation("", scan.get("purchase_facts")):
        return "", "Receipt marked canceled. Check the posted charge."
    if match.get("possible_split") or scan.get("equal_payment_hint"):
        return "", "Check the separate payments before linking this receipt."
    if any(scan.get(k) for k in ("currency_conflict", "currency_unrecognized", "card_charge_conflict",
                                  "total_amount_conflict", "incomplete_pages", "vendor_conflict")):
        return "", "Check the conflicting or incomplete receipt fields."
    evidence = receipt_match_evidence(line, scan)
    # Compare a compatible printed symbol in the card's unit without changing the scan.
    unit = _txn_currency(line)
    if (not scan.get("currency") and scan.get("currency_symbol") and unit
            and compatible_symbol(scan["currency_symbol"], unit)
            and not any(scan.get(k) for k in ("card_payments", "card_charged_amount", "explicit_card_charge"))):
        evidence = receipt_match_evidence(line, {**scan, "currency": unit})
    if not evidence.exact_amount:
        if evidence.separate_payments:
            return "", "Choose the correct individual receipt payment."
        if evidence.amount_delta is not None:
            amount = scan.get("card_charged_amount") if scan.get("explicit_card_charge") else scan.get("total_amount")
            if amount is None:
                amount = scan.get("matched_amount")
            return "", f"Receipt amount differs ({amount} {unit}). Choose the correct receipt."
        return "", "Check the receipt amount and currency before linking."
    if evidence.date_gap is None or evidence.date_gap > DEFAULT_DATE_WINDOW_DAYS:
        return "", "Check the purchase date before linking this receipt."
    scores = match.get("suggestion_scores")
    score = scores.get(scan["source_file"]) if isinstance(scores, dict) else None
    if match.get("decision") == "no_match" or type(score) is not int or not 60 <= score <= 100:
        return "", "Review this receipt in Matching before linking."
    seller = seller_identity(scan.get("vendor"))
    for other in alternatives:
        other_score = scores.get(other.get("source_file"))
        if type(other_score) is not int or score - other_score >= 5:
            continue
        if seller and seller == seller_identity(other.get("vendor")):
            continue
        # Compare only alternatives that can actually settle this charge.
        _, issue = review_payment(line, other, match)
        if not issue:
            return "", "Different sellers have similar evidence for this payment. Choose the correct receipt."
    return evidence.receipt_payment, ""


def competing_payment(line: dict, other: dict) -> bool:
    """A seller-only suggestion with an incompatible total cannot settle either side of a pair."""
    unit = _txn_currency(line)
    charge = parse_amount(line.get("amount"), unit)
    total = parse_amount(other.get("total_amount"), unit)
    if not charge or not total or any(other.get(field) for field in (
        "card_payments", "explicit_card_charge", "card_charged_amount", "equal_payment_hint",
        "card_charge_conflict", "total_amount_conflict", "currency_conflict", "incomplete_pages",
        "tip_amount", "pre_tip_amount",
    )):
        return True
    if (other.get("currency") and literal_currency(other["currency"]) != unit) or line.get("billed_amount"):
        return True
    return abs(total - charge) <= 0.50 or abs(total - 2 * charge) <= 0.50


def verified_pair_proposals(
    lines: list[dict], scans: list[dict], matches: dict[str, dict], approved: dict[str, dict],
    reserved: dict[str, set[str]], owners: dict[str, str], options: list[str],
) -> dict[str, dict]:
    """Resolve both sides together from the entire cache, including rows outside a selected rescan."""
    proposals = {}
    for scan in scans:
        keys = verified_pair_keys(scan)
        if not keys or shows_cancellation("", scan.get("purchase_facts")):
            continue
        path = scan["source_file"]
        used = reserved.get(path, set())
        if not used.issubset(keys) or len(used) >= len(keys):
            continue
        hint, proof = scan["equal_payment_hint"], scan["verified_pair"]
        unit, amount = hint["currency"], hint["amount"]
        day = _to_date(proof["date"])
        category = proof["category"]
        printed = _to_date(scan.get("receipt_date") or scan.get("transaction_date"))
        if (not day or (printed and abs((printed - day).days) > DEFAULT_DATE_WINDOW_DAYS)
                or (scan.get("date_edited") and printed != day)):
            continue
        nearby = [line for line in lines if not line.get("manual_kind") and _txn_currency(line) == unit
                  and (d := _to_date(line.get("transaction_date"))) and abs((d - day).days) <= DEFAULT_DATE_WINDOW_DAYS]
        if any(parse_amount(line.get("amount"), unit) == scan["total_amount"] for line in nearby):
            continue
        pair = [line for line in nearby if parse_amount(line.get("amount"), unit) == amount
                and _to_date(line.get("transaction_date")) == day]
        ids = sorted(str(line.get("line_id") or "").strip() for line in pair)
        if len(ids) != 2 or not ids[0] or ids[0] == ids[1] or owners.get(ids[0]) != owners.get(ids[1]):
            continue
        sellers = {seller_identity(line.get("merchant_name")) for line in pair}
        if len(sellers) != 1 or "" in sellers or any(
            line.get("scrape_issue") or expense_family(line.get("expense_type_override") or line["merchant_name"]) != category
            for line in pair
        ):
            continue
        # A newly imported alternative must invalidate a stale proposal, even
        # when the old shortlist still contains just this file.
        if any(
            other["source_file"] != path
            and not (scan.get("document_text_hash") and scan["document_text_hash"] == other.get("document_text_hash"))
            and literal_currency(other.get("currency")) == unit
            and parse_amount(other.get("total_amount"), unit) in (amount, scan["total_amount"])
            and (other_day := _to_date(other.get("receipt_date") or other.get("transaction_date")))
            and abs((other_day - day).days) <= DEFAULT_DATE_WINDOW_DAYS
            and Path(other["source_file"]).is_file() for other in scans
        ):
            continue
        pending = {}
        for lid, key in zip(ids, keys):
            match = matches.get(lid, {})
            if lid in approved:
                if (approved[lid].get("source_file") == path and approved[lid].get("receipt_payment") == key
                        and match.get("best_receipt") == path and match.get("receipt_payment") == key):
                    continue
                break
            if (key in used or match.get("best_receipt") or match.get("decision") != "review"
                    or (match.get("review_receipts") or [])[:1] != [path] or path not in (match.get("suggestion_scores") or {})):
                break
            label = match.get("suggested_expense_type")
            if label in options and expense_family(label) not in ("", category):
                break
            if label not in options:
                label = vendor_expense_type(category, options, {}, fallback=False)
            pending[lid] = {
                "best_receipt": path, "receipt_payment": key, "confidence": 0.55, "auto_matched": True,
                "reason": (f"Two printed payments of {amount:,.2f} {unit} on {day} match two card charges "
                           f"and the itemized total of {scan['total_amount']:,.2f} {unit}. Check the seller and both charges."),
                "suggested_expense_type": label,
            }
        else:
            if len(pending) + len(used) == 2:
                proposals.update(pending)
    return proposals


def _billing_hint(line: dict, scan: dict, unit: str, charge: float | None) -> str:
    """Compare two amounts actually posted by the issuer. Never infer an exchange rate."""
    if not line.get("billed_amount") or not charge or not literal_currency(unit) or line.get("scrape_issue"):
        return ""
    if any(scan.get(k) for k in (
        "card_payments", "card_charge_conflict", "currency_conflict", "total_amount_conflict",
        "incomplete_pages", "transaction_canceled", "currency_unrecognized", "equal_payment_hint",
    )):
        return ""
    billed = line["billed_amount"]
    code = literal_currency(_txn_currency({"currency": line.get("billed_currency"), "amount": billed}))
    if not code or code == unit:
        return ""
    card = scan.get("explicit_card_charge")
    if literal_currency(scan.get("card_charged_currency" if card else "currency")) != code:
        return ""
    total = parse_amount(scan.get("card_charged_amount" if card else "total_amount"), code)
    amount = parse_amount(billed, code)
    if not total or not amount or (amount < 0) != (charge < 0) or (amount < 0) != (total < 0):
        return ""
    delta = round(abs(total - amount), 6)
    if delta > min(.50, abs(amount) * .01):
        return ""
    return f"{'close to' if delta else 'matches'} billed amount {amount} {code}"


def rank_suggestions(
    lines: list[dict], scans: list[dict], matches: dict[str, dict[str, Any]],
    approved: dict[str, dict], aliases: dict[str, str],
) -> None:
    """Combine both providers' shortlists with local evidence after payment allocation."""
    from local_receipts import photo_taken_date

    reservations = receipt_reservations(scans, approved, matches)
    camera_days = {}
    # A split is evidence for one particular receipt and set of lines.
    # The model may have returned other tipped receipts for the same line.
    # A one-row rescan can still show a printed payment for review. It cannot
    # claim the other card line or create a second payment identity.
    splits = _possible_split_groups(
        lines, scans, aliases, reservations, DEFAULT_DATE_WINDOW_DAYS, allow_single=True,
    ) if sum(not line.get("manual_kind") for line in lines) == 1 or any(
        m.get("possible_split") for m in matches.values()
    ) else {}
    for index, line in enumerate(lines):
        if line.get("manual_kind") == "mileage":
            continue
        lid = str(line.get("line_id") or "").strip()
        match = matches.get(lid)
        if not match or match.get("best_receipt") or match.get("decision") not in ("review", "no_match"):
            continue
        existing = set(match.get("review_receipts") or ())
        model = match.get("review_receipt_scores") or {}
        scores = {}
        reasons = {}
        unit = _txn_currency(line)
        charge = parse_amount(line.get("amount"), unit)
        day = _to_date(line.get("transaction_date") or line.get("date"))
        for scan in scans:
            path = scan.get("source_file")
            if not path or lid in scan.get("_rejected_lines", ()):
                continue
            if line.get("manual_kind") == "cash" and has_card_payment_evidence(scan):
                continue
            e = receipt_match_evidence(line, scan, aliases)
            split = path in splits.get(index, ())
            if not split and payment_is_reserved(reservations, path, e.receipt_payment):
                continue
            delta, gap, photo = e.amount_delta, e.date_gap, e.photo_days_after
            if split and verified_pair_keys(scan):
                gap = 0  # The split group already required the printed payment day.
            stated = scan.get("card_charged_amount") if scan.get("explicit_card_charge") else scan.get("total_amount")
            paid = parse_amount(stated, str(scan.get("currency") or ""))
            if charge and paid and not e.separate_payments and (charge < 0) != (paid < 0):
                continue
            # A bare number is useful for retrieval only. Never manufacture a
            # settlement currency, overwrite the printed date or reverse a refund.
            unknown = (
                delta is None and unit and charge is not None and charge > 0
                and not scan.get("currency") and compatible_symbol(scan.get("currency_symbol"), unit)
                and not any(scan.get(k) for k in (
                    "currency_unrecognized", "currency_conflict", "total_amount_conflict", "card_charge_conflict",
                    "incomplete_pages", "card_payments", "card_charged_amount", "explicit_card_charge",
                ))
            )
            if unknown and (total := parse_amount(scan.get("total_amount"), unit)) is not None and total > 0:
                delta = round(abs(total - charge), 6)
            near = gap is not None and gap <= 3
            partial_gap = None
            if day and gap is None and (key := scan.get("date_month_day")) and not scan.get("date_edited"):
                partial_gap = min((abs(i) for i in range(-3, 4)
                                   if (day + timedelta(days=i)).isoformat()[5:] == key), default=None)
            billing = _billing_hint(line, scan, unit, charge) if near and delta is None and e.merchant_matches else ""
            if path not in existing and not split and not billing and not (delta is not None and delta <= .05):
                continue
            # A year can be badly transcribed. Require the same printed
            # month and day plus the actual camera day to surface this case.
            if (day and gap and gap > 300 and delta == 0 and not scan.get("date_edited")
                    and scan.get("date_source") == "transcription"
                    and (printed := _to_date(scan.get("receipt_date")))
                    and (printed.month, printed.day) == (day.month, day.day)):
                if path not in camera_days:
                    camera_days[path] = _to_date(photo_taken_date(Path(path)))
                if camera_days[path] == day:
                    photo = 0
            similar = merchant_name_similarity(str(line.get("merchant_name") or ""), str(scan.get("vendor") or ""))
            seller = e.merchant_matches or similar >= .75
            if path not in existing and not split and not (
                (near or partial_gap is not None or photo == 0) and (seller or delta == 0)
            ):
                continue

            # A model may have scored only seller names. A zero in that task
            # must not erase independent agreement on a payment and date.
            score = 0
            hints = []
            if split:
                score += 60
                hints.append("possible split payment")
                if isinstance(hint := scan.get("equal_payment_hint"), dict):
                    hints.append(f"two printed payments of {hint['amount']} {hint['currency']}")
            elif billing:
                score += 30
                hints.append(billing)
            elif unknown and delta is not None and delta <= .05:
                score += 29 if delta == 0 else 20
                hints.append("same number, check currency" if delta == 0 else "close total, check currency")
            elif e.exact_amount:
                score += 40 if scan.get("currency_inferred") else 45
                hints.append("exact amount, verify currency" if scan.get("currency_inferred") else "exact charge")
            elif delta is not None and delta <= .50:
                score += 25 if delta <= .05 else 14
                hints.append("close total")
            if near:
                score += 25 - 4 * gap
                hints.append("same day" if gap == 0 else f"{gap} day{'s' if gap != 1 else ''} apart")
            elif partial_gap is not None:
                score += 15 - 3 * partial_gap
                hints.append("month and day agree" if not partial_gap else "nearby month and day")
            elif photo is not None:
                score += 10 - 2 * photo
                hints.append("photo timing only" if gap is None else "photo date agrees, printed date differs")
            elif gap is not None and gap <= 7:
                score += 8
                hints.append(f"{gap} days apart")
            if seller:
                score += 25 if e.merchant_matches else round(20 * similar)
                hints.append("seller agrees" if e.merchant_matches else "similar seller")
            if delta is not None and delta > .50 and not split:
                hints.append("different total")
            if delta is None and not split and not billing:
                hints.append("verify charge and currency")
            if not seller:
                hints.append("check seller")
            if scan.get("transaction_canceled"):
                hints.append("marked canceled, verify charge")
            if scan.get("date_month_day"):
                hints.append("check estimated year" if gap is not None else "year unknown")
            elif scan.get("date_basis") == "photo_order":
                hints.append("check date order")
            elif gap is None and photo is None:
                hints.append("date unconfirmed")
            if path in model:
                score += round(model[path] / 10)
            # Rank the evidence, even for a model tie. Leave approval eligibility
            # and the confidence of actual links entirely separate.
            unverified = split or billing or scan.get("date_month_day") or scan.get("date_source") == "transcription_unverified"
            limit = 84 if unverified else 100
            if e.filename_reason:
                hints = [e.filename_reason]
                limit = 70 if scan.get("currency") else 66
            scores[path] = min(49 if scan.get("transaction_canceled") else limit, score)
            reasons[path] = " · ".join(hints) or "Check the original"
        order = sorted(scores, key=lambda p: (-scores[p], -model.get(p, 0), p))[:6]
        match["review_receipts"] = order
        match["suggestion_scores"] = {p: scores[p] for p in order}
        match["suggestion_reasons"] = {p: reasons[p] for p in order}
        if existing and not order:
            match.update(decision="no_match", reason="No eligible receipt remains for this charge.")
        if order and order[0] not in existing:
            match.update(decision="review", reason="Check the suggested receipt against the original before linking.")
        if len(order) > 1 and scores[order[0]] - scores[order[1]] < 5 and not match.get("possible_split"):
            match.update(decision="review", reason="The leading scores are close. Compare the originals before linking.")
