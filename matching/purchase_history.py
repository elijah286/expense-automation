"""Conservative local hints for charges without a linked receipt."""
from __future__ import annotations

import re

from classification.service import (
    INFLIGHT_WIFI, bundled_service, inflight_purchase, item_expense_type, service_label,
)
from expense_lines_cache import approval_matches_receipt
from expense_match_normalize import parse_transaction_amount
from matching.pipeline import classification_seller
from matching.receipt_details import valid_rich_description
from receipt_ai import purchased_items, receipt_scan_conflicts


def _descriptor(line: dict) -> str:
    name = str(line.get("merchant_name") or "").strip().casefold()
    return re.sub(r"\s+#?\d{6,}$", "", name)


def _price(line: dict):
    return parse_transaction_amount(str(line.get("amount") or ""), str(line.get("currency") or ""))


def _usable(scan: dict) -> bool:
    return not (receipt_scan_conflicts(scan) or scan.get("card_payments") or scan.get("vendor_conflict")
                or scan.get("items_incomplete") or scan.get("transaction_canceled") or scan.get("vendor_from_filename"))


class PurchaseHistory:
    """Keep prior products separate from the candidate receipts for this charge."""

    def __init__(self, scans: list[dict], lines: list[dict], matches: dict, approvals: dict, reports: list[dict]):
        self.sellers: dict[str, list[dict]] = {}
        self.inflight: dict[str, list[tuple[dict, dict]]] = {}

        def record(line: dict, match: dict, approval: dict, sources: dict) -> None:
            if not inflight_purchase(_descriptor(line)) or approval.get("receipt_payment"):
                return
            if not approval_matches_receipt(match, approval):
                return
            scan = sources.get(approval["source_file"])
            if scan and _usable(scan):
                self.inflight.setdefault(_descriptor(line), []).append((line, scan))

        sources = {scan.get("source_file"): scan for scan in scans}
        for line in lines:
            lid = line.get("line_id")
            record(line, matches.get(lid, {}), approvals.get(lid, {}), sources)
        for report in reports:
            if report.get("recovered"):
                continue
            archived = {r["source_file"]: r["analysis"] for r in report.get("receipts", [])
                        if r.get("source_file") and isinstance(r.get("analysis"), dict)}
            for row in report.get("expenses", []):
                if row.get("kind") == "credit_card":
                    record(row.get("raw_line") or {}, row.get("match") or {}, row.get("approval") or {}, archived)
            self._remember_sellers(archived.values())
        self._remember_sellers(scans)

    def _remember_sellers(self, scans) -> None:
        for scan in scans:
            if _usable(scan) and (seller := classification_seller(scan.get("vendor"))):
                self.sellers.setdefault(seller, []).append(scan)

    def suggest(self, line: dict, options: list[str]) -> dict[str, str]:
        merchant = _descriptor(line)
        if inflight_purchase(merchant):
            price = _price(line)
            previous = [scan for old, scan in self.inflight.get(merchant, [])
                        if old.get("merchant_name") != line.get("merchant_name") and _price(old) == price]
            if not price or price[0] <= 0 or not previous:
                return {}
            for scan in previous:
                goods = purchased_items(scan.get("purchased_items"))
                if (bundled_service(goods) != INFLIGHT_WIFI or scan.get("currency") != price[1]
                        or scan.get("total_amount") != float(price[0])):
                    return {}
            category = service_label(INFLIGHT_WIFI, options)
            description = "Likely inflight Wi-Fi"
        else:
            scans = self.sellers.get(classification_seller(line.get("merchant_name")), [])
            if not scans:
                return {}
            for scan in scans:
                goods = purchased_items(scan.get("purchased_items"))
                if item_expense_type(goods, ["Meals"]) != "Meals":
                    return {}
            category = service_label("meals", options)
            description = f"Meal at {scans[0]['vendor']}"
        if not category:
            return {}
        return {"suggested_expense_type": category, "inferred_description": valid_rich_description(description)}
