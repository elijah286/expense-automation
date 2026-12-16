"""Rebuildable purchase index and separate, durable user decisions."""
from __future__ import annotations

from dataclasses import asdict
import logging
from pathlib import Path
from threading import RLock

from expense_lines_cache import (
    ANALYSES_SNAPSHOT_FILENAME, APPROVED_MATCH_FILENAME, EXPENSE_LINES_FILENAME, RECEIPT_MATCH_FILENAME,
    PENDING_DELETION_FILENAME, SUBMITTED_RECEIPTS_FILENAME,
)
from matching.purchase_history import Purchase, PurchaseHistory, observations, vendor_key, vendor_digest
from persistence.atomic_json import atomic_write_json, load_json_or_quarantine


class VendorMemoryStore:
    def __init__(self, root: Path):
        self.root = root
        self.index = root / "vendor_memory.json"
        self.preferences = root / "vendor_memory_preferences.json"
        self.lock = RLock()

    def _signature(self, options):
        paths = [self.root / name for name in (
            ANALYSES_SNAPSHOT_FILENAME, APPROVED_MATCH_FILENAME, EXPENSE_LINES_FILENAME,
            RECEIPT_MATCH_FILENAME, PENDING_DELETION_FILENAME, SUBMITTED_RECEIPTS_FILENAME, "state.json",
        )]
        paths.extend(sorted((self.root / "submission_history").glob("*/report.json")))
        stamps = {}
        for path in paths:
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            stamps[str(path.relative_to(self.root))] = [stat.st_mtime_ns, stat.st_size]
        return {"version": 1, "options": options, "sources": stamps}

    def load(self, options, inputs, *, rebuild=False):
        with self.lock:
            prefs = load_json_or_quarantine(self.preferences, {})
            signature = self._signature(options)
            cache = {} if rebuild else load_json_or_quarantine(self.index, {})
            if isinstance(cache, dict) and cache.get("signature") == signature:
                try:
                    return PurchaseHistory.from_cache(cache["rows"], options, prefs)
                except (TypeError, ValueError, KeyError):
                    pass
            ignored = set(prefs.get("ignored", []))
            rows = [asdict(p) for p in observations(*inputs(), options)
                    if vendor_digest(p.vendor, p.id) not in ignored]
            # A source may have changed during collection. A stale signature forces
            # the next read to refresh rather than pinning an inconsistent snapshot.
            if rows or self.index.exists():
                try:
                    atomic_write_json(self.index, {"signature": signature, "rows": rows})
                except OSError:
                    # An optional acceleration file must not prevent reviewing a report.
                    if rebuild:
                        raise
                    logging.getLogger(__name__).warning("Could not cache vendor history. Using in-memory results.")
            return PurchaseHistory.from_cache(rows, options, prefs)

    def record(self, line, category):
        if not vendor_key(line.get("merchant_name")):
            return
        with self.lock:
            prefs = load_json_or_quarantine(self.preferences, {})
            purchase = Purchase.charge(line, "Correction", category)
            prefs.setdefault("corrections", {})[purchase.id] = asdict(purchase)
            prefs["ignored"] = sorted(set(prefs.get("ignored", [])) - {vendor_digest(purchase.vendor, purchase.id)})
            atomic_write_json(self.preferences, prefs)

    def edit(self, history, vendor, *, default=None, forget=False, purchase_id="", category=""):
        with self.lock:
            prefs = load_json_or_quarantine(self.preferences, {})
            defaults = prefs.setdefault("defaults", {})
            edits = prefs.setdefault("corrections", {})
            rows = history.by_vendor.get(vendor, [])
            if not rows and vendor not in defaults and vendor not in history.earlier:
                raise ValueError("Vendor history changed. Refresh the list.")
            if forget:
                defaults.pop(vendor, None)
                ignored = set(prefs.get("ignored", []))
                for identity in history.evidence_ids[vendor]:
                    ignored.add(vendor_digest(vendor, identity))
                    edits.pop(identity, None)
                prefs["ignored"] = sorted(ignored)
                prefs["forgotten"] = sorted(set(prefs.get("forgotten", [])) | {vendor_digest(vendor)})
            elif purchase_id:
                row = next((p for p in rows if p.id == purchase_id), None)
                if not row:
                    raise ValueError("This purchase has changed. Refresh the list.")
                edits[row.id] = {**asdict(row), "category": category, "product": "", "source": "Correction"}
            elif default:
                defaults[vendor] = default
            else:
                defaults.pop(vendor, None)
            atomic_write_json(self.preferences, prefs)
            if forget:
                self.index.unlink(missing_ok=True)
