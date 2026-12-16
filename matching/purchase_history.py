"""Local purchase evidence. Never use a suggested type as a confirmed observation."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from hashlib import sha256
import re

from classification.service import (
    INFLIGHT_WIFI, bundled_service, inflight_purchase, item_expense_type, service_label,
)
from expense_lines_cache import approval_matches_receipt
from expense_match_normalize import parse_to_iso_date, parse_transaction_amount
from matching.pipeline import classification_seller, seller_identity
from matching.receipt_details import valid_rich_description
from receipt_ai import purchased_items, receipt_scan_conflicts


def vendor_key(name: object) -> str:
    # Keep branch numbers, remove only long payment references.
    name = re.sub(r"\s+#?\d{6,}$", "", str(name or "").strip())
    key = classification_seller(name)
    if not key and inflight_purchase(name):
        key = seller_identity(name)
    return key


def _hash(*parts) -> str:
    return sha256(repr(parts).encode()).hexdigest()


def vendor_digest(key: str, *ids: str) -> str:
    return _hash(key, *ids)


def _price(line: dict) -> tuple[str, str]:
    price = parse_transaction_amount(str(line.get("amount") or ""), str(line.get("currency") or ""))
    return (format(price[0].normalize(), "f"), price[1]) if price else ("", "")


def line_key(line: dict) -> str:
    day = parse_to_iso_date(str(line.get("transaction_date") or ""))
    price = _price(line)
    # Distinct posted charges can have identical prices on the same day. The
    # local line ID survives a refresh, while the other fields guard reused IDs.
    return _hash("charge", seller_identity(line.get("merchant_name")), day, price, line.get("line_id"))


def _usable(scan: dict) -> bool:
    return not (receipt_scan_conflicts(scan) or scan.get("card_payments") or scan.get("vendor_conflict")
                or scan.get("items_incomplete") or scan.get("transaction_canceled") or scan.get("vendor_from_filename"))


def _product(scan: dict, options: list[str]) -> tuple[str, str]:
    goods = purchased_items(scan.get("purchased_items"))
    if not goods or not _usable(scan):
        return "", ""
    category = item_expense_type(goods, options)
    service = bundled_service(goods)
    if service == INFLIGHT_WIFI:
        return "Inflight Wi-Fi", category
    if service == "hotel":
        return "Room with breakfast", category
    # Only retain a product family. Item text can include ticket numbers or names.
    families = ["Meals", "Hotel", "Airfare", "Parking", "Car rental", "Fuel", "Taxi", "Office supplies"]
    family = item_expense_type(goods, families)
    if family == "Meals" and all(re.search(r"\b(?:coffee|espresso|latte|cappuccino|mocha)s?\b",
                                            g["description"], re.I) for g in goods):
        family = "Coffee"
    return family or category, category


@dataclass(frozen=True)
class Purchase:
    id: str
    vendor: str
    name: str
    source: str
    category: str
    product: str = ""
    date: str = ""
    amount: str = ""
    currency: str = ""
    receipt_id: str = ""

    @classmethod
    def charge(cls, line, source, category, product="", receipt_id=""):
        vendor = vendor_key(line.get("merchant_name"))
        name = re.sub(r"\s+#?\d{6,}$", "", str(line.get("merchant_name") or "").strip())
        return cls(line_key(line), vendor, name, source, category, product,
                   parse_to_iso_date(str(line.get("transaction_date") or "")), *_price(line), receipt_id)


def _receipt_id(scan: dict) -> str:
    day = scan.get("receipt_date") or scan.get("transaction_date")
    # Multiple exports of one purchase must not manufacture confidence.
    price = _price({"amount": scan.get("total_amount"), "currency": scan.get("currency")})
    return _hash("scan", vendor_key(scan.get("vendor")), day, price if price[0] else scan.get("total_amount"),
                 "" if day and scan.get("total_amount") else scan.get("source_file"))


def observations(scans, lines, matches, approvals, reports, options):
    """Reconstruct evidence from scans and explicit decisions, independent of receipt reservations."""
    def charges(entries, sources):
        for line, match, approval, submitted in entries:
            if line.get("manual_kind") or not vendor_key(line.get("merchant_name")):
                continue
            scan = sources.get(approval.get("source_file")) if (
                approval_matches_receipt(match, approval) and not approval.get("receipt_payment")
            ) else None
            manual = line.get("expense_type_override") or (
                match.get("suggested_expense_type") if match.get("category_edited") else ""
            )
            product, category = _product(scan, options) if scan else ("", "")
            if product == "Inflight Wi-Fi" and _price(line) != _price({
                "amount": scan.get("total_amount"), "currency": scan.get("currency"),
            }):
                product, category = "", ""
            rid = _receipt_id(scan) if scan else ""
            if manual:
                yield Purchase.charge(line, "Correction", manual, product if category == manual else "", rid)
            elif category:
                yield Purchase.charge(line, "Receipt", category, product, rid)
            elif (submitted and not submitted.casefold().startswith("miscellaneous")
                  and not match.get("suggested_expense_type") and not match.get("inferred_description")):
                yield Purchase.charge(line, "Report", submitted, receipt_id=rid)
            elif scan and _usable(scan) and scan.get("purchased_items"):
                yield Purchase.charge(line, "Receipt", "", product, rid)

    all_scans = list(scans)
    for report in reports:
        if report.get("recovered"):
            continue
        archived = {r["source_file"]: r["analysis"] for r in report.get("receipts", [])
                    if r.get("source_file") and isinstance(r.get("analysis"), dict)}
        all_scans.extend(archived.values())
        yield from charges(((row.get("raw_line") or {}, row.get("match") or {}, row.get("approval") or {},
                             row.get("expense_type")) for row in report.get("expenses", [])
                            if row.get("kind") == "credit_card"), archived)
    yield from charges(((line, matches.get(line.get("line_id"), {}), approvals.get(line.get("line_id"), {}), "")
                        for line in lines), {s.get("source_file"): s for s in scans})
    for scan in all_scans:
        name = str(scan.get("vendor") or "").strip()
        vendor = vendor_key(name)
        if vendor and _usable(scan) and scan.get("purchased_items"):
            product, category = _product(scan, options)
            yield Purchase(_receipt_id(scan), vendor, name, "Receipt", category, product,
                           str(scan.get("receipt_date") or ""), *_price({
                               "amount": scan.get("total_amount"), "currency": scan.get("currency"),
                           }))


class PurchaseHistory:
    """One vote per distinct purchase. A mixed seller does not get a majority default."""

    def __init__(self, scans, lines, matches, approvals, reports, *, options=None, preferences=None, cached=None):
        self.options = options if options is not None else [
            "Meals", "Hotel", "Airfare", "Miscellaneous Travel", "Transportation",
        ]
        prefs = preferences or {}
        self.defaults = prefs.get("defaults", {})
        self.earlier = {}
        self.forgotten = set(prefs.get("forgotten", []))
        self.by_vendor = defaultdict(list)
        rows = (list(observations(scans, lines, matches, approvals, reports, self.options))
                if cached is None else [Purchase(**row) for row in cached])
        rows.extend(Purchase(**row) for row in prefs.get("corrections", {}).values())
        # Keep the underlying receipt IDs even when a correction replaces a
        # charge. Forget must also exclude the standalone scan on the next rebuild.
        self.evidence_ids = defaultdict(set)
        for p in rows:
            self.evidence_ids[p.vendor].add(p.id)
            if p.receipt_id:
                self.evidence_ids[p.vendor].add(p.receipt_id)
        linked = {(p.vendor, p.receipt_id) for p in rows if p.receipt_id}
        corrected = {p.id for p in rows if p.source == "Correction"}
        corrections = prefs.get("corrections", {})
        seen = set()
        for p in sorted(rows, key=lambda p: p.date, reverse=True):
            if (p.vendor, p.id) in linked:
                continue
            # Preserve conflicting evidence rather than treating a duplicate as a second vote.
            key = (p.vendor, p.id, p.category, p.product)
            if p.id in corrections and asdict(p) != corrections[p.id]:
                continue
            if key in seen or (p.id in corrected and p.source != "Correction"):
                continue
            seen.add(key)
            self.by_vendor[p.vendor].append(p)

    @classmethod
    def from_cache(cls, rows, options, prefs):
        return cls([], [], {}, {}, [], options=options, preferences=prefs, cached=rows)

    def include_legacy(self, memory):
        # A historic single-label lookup has no purchase count or confirmation.
        for name, category in memory.items():
            key = vendor_key(name)
            if key and vendor_digest(key) not in self.forgotten and key not in self.by_vendor:
                self.earlier.setdefault(key, set()).add(category)

    def mixed(self, line):
        rows = self.rows(line)
        default = self.defaults.get(vendor_key(line.get("merchant_name")))
        return default not in self.options and len({p.category for p in rows}) > 1

    def rows(self, line, scan=None):
        key = line_key(line)
        rid = _receipt_id(scan) if scan else None
        return [p for p in self.by_vendor.get(vendor_key(line.get("merchant_name")), ())
                if p.id != key and (not rid or rid not in (p.id, p.receipt_id))][:100]

    def summary(self):
        result = []
        for key in self.by_vendor.keys() | self.defaults.keys() | self.earlier.keys():
            rows = self.by_vendor.get(key, [])[:100]
            counts = Counter(p.category or "Unclear" for p in rows)
            top, count = counts.most_common(1)[0] if counts else ("", 0)
            result.append(dict(key=key, name=rows[0].name if rows else key.title(), count=len(rows),
                               consistency=round(count * 100 / len(rows)) if rows else 0,
                               category=top if len(counts) == 1 else "Mixed" if rows else "",
                               default=self.defaults.get(key, ""), counts=dict(counts),
                               earlier=sorted(self.earlier.get(key, ())),
                               purchases=[asdict(row) for row in rows]))
        return sorted(result, key=lambda row: row["name"].casefold())

    def legacy(self, memory):
        return {name: category for name, category in memory.items()
                if (key := vendor_key(name)) not in self.by_vendor and key not in self.defaults
                and vendor_digest(key) not in self.forgotten}

    def context(self, line, scan, options):
        """Only anonymous, bounded aggregates go to the on-device prompt."""
        amount, code = _price(line)
        groups = defaultdict(list)
        for p in self.rows(line, scan):
            if p.category in options:
                groups[p.category, p.product, p.source].append(p)
        examples = []
        for (category, product, source), group in groups.items():
            prices = [float(p.amount) for p in group if p.amount and p.currency == code]
            item = dict(category=category, product=product, evidence=source, purchases=len(group))
            if prices and amount:
                item.update(currency=code, minimum=min(prices), maximum=max(prices))
            examples.append(item)
        return sorted(examples, key=lambda e: (e["evidence"] == "Correction", e["purchases"]), reverse=True)[:6]

    def suggest(self, line, options):
        vendor = vendor_key(line.get("merchant_name"))
        if not vendor:
            return {}
        default = self.defaults.get(vendor)
        if default in options:
            return dict(suggested_expense_type=default, category_reason="Your default for this vendor.")
        rows = self.rows(line)
        amount, code = _price(line)
        if inflight_purchase(vendor):
            same = [p for p in rows if p.amount == amount and p.currency == code and p.receipt_id]
            if (amount and float(amount) > 0 and same and all(p.product == "Inflight Wi-Fi" for p in same)
                    and (category := service_label(INFLIGHT_WIFI, options))):
                return dict(suggested_expense_type=category, inferred_description="Likely inflight Wi-Fi",
                            category_reason="Moderate confidence · An approved Wi-Fi receipt has the same billing pattern, amount and currency.")
            return {}
        if not rows or len({p.category for p in rows}) != 1:
            return {}
        category = rows[0].category
        if category not in options or ":" in category or category.casefold().startswith("miscellaneous"):
            return {}
        strong = [p for p in rows if p.source in ("Correction", "Receipt")]
        if not strong:
            return {}
        reason = ("Your earlier correction for this vendor." if strong[0].source == "Correction"
                  else "An itemized receipt from this vendor supports this type.")
        if len(strong) > 1:
            reason = f"{len(strong)} prior purchases with receipts or corrections agree on this type."
        confidence = "High" if len(strong) >= 3 else "Moderate"
        result = dict(suggested_expense_type=category, category_reason=f"{confidence} confidence · {reason}")
        if category == service_label("meals", options):
            result["inferred_description"] = valid_rich_description(f"Meal at {rows[0].name}")
        return result
