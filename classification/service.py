from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from typing import Any


# Evidence is expressed in terms of services and products. The labels returned
# to Oracle always come from the user's configured options.
INFLIGHT_WIFI = "inflight wi fi"
_INFLIGHT = (INFLIGHT_WIFI, "inflight wifi", "wi fi", "wifi", "internet access", "internet",
             "wireless internet", "miscellaneous travel")
_LODGING = ("hotel", "lodging", "accommodation")
_MEALS = ("meals", "employee meals", "meal", "food")
_CUES = (
    (r"guest room|room nights?|overnight stay|accommodation|lodging|hotel|motel|resort|hostel|inn",
     _LODGING),
    (r"airlines?|airways|airfare|flight|air travel|boarding pass|checked baggage", ("airfare", "air travel", "flight")),
    (r"car rental|rental (?:car|vehicle)|rent a car|vehicle hire", ("car rental", "rental car", "transportation")),
    (r"coffees?|cappuccinos?|lattes?|mochas?|restaurant|bistro|cafe|tea house|meals?|breakfast|lunch|dinner|diner|grill|pizza|bakery|espresso|sandwich|catering|eats",
     _MEALS),
    (r"parking|valet|car park|garage fee", ("parking", "transportation")),
    (r"gas station|gasoline|petrol|diesel|fuel", ("fuel", "gas", "transportation")),
    (r"ev charging|charg(?:e|ing) ?(?:station|point|network)|supercharger|electric vehicle|kwh",
     ("ev charging", "transportation", "fuel", "gas")),
    (r"taxi|cab|rideshare|ride share|trip|metro|transit|shuttle|bus fare|train ticket|railway",
     ("ground transportation", "transportation", "taxi")),
    (r"office suppl(?:y|ies)|stationery|printer paper|toner", ("office supplies", "miscellaneous supplies")),
    (r"maintenance|cleaning|pest (?:manag\w*|control|service)|exterminat\w*|plumbing|repairs?",
     ("maintenance", "facilities", "services")),
)
_FALLBACKS = ("miscellaneous", "other", "general expenses")
_GENERIC = {"miscellaneous", "other", "general", "expenses", "expense", "service", "services", "fee", "fees", "supplies"}


def _norm_merchant(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def _words(value: object) -> str:
    text = unicodedata.normalize("NFKD", _norm_merchant(value))
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in text if not unicodedata.combining(c))))


def _from_evidence(text: str, options: list[str]) -> str:
    """Prefer specific, literal portal labels. Abstain on equally good alternatives."""
    words = _words(text)
    if not words:
        return ""
    allowed: dict[str, set[str]] = {}
    for label in options:
        if ":" not in label:
            allowed.setdefault(_words(label), set()).add(label)
            allowed.setdefault(_words(label.split(" (", 1)[0]), set()).add(label)
    literal = [
        name for name in allowed if set(name.split()) - _GENERIC and len(name) >= 3
        and f" {name} " in f" {words} "
    ]
    if literal:
        longest = max(len(name.split()) for name in literal)
        choices = set().union(*(allowed[name] for name in literal if len(name.split()) == longest))
        return choices.pop() if len(choices) == 1 else ""
    choices = set()
    for pattern, hints in _CUES:
        if re.search(rf"\b(?:{pattern})\b", words):
            for hint in hints:
                if hint in allowed:
                    choices.update(allowed[hint])
                    break
    return choices.pop() if len(choices) == 1 else ""


def expense_family(value: object) -> str:
    """Identify one service category without a portal fallback or a learned alias."""
    return _from_evidence(str(value or ""), [labels[0] for _, labels in _CUES])


def _history_key(merchant: str) -> str:
    # Strip variable numeric payment references, retaining branch names.
    return re.sub(r"(?:^| )\d{6,}$", "", _words(merchant))


def inflight_purchase(merchant: str) -> bool:
    return bool(re.search(r"\b(?:inflt|in[ -]?flight)\b", merchant, re.I))


def vendor_expense_type(merchant: object, options: list[str], memory: dict[str, str], *, fallback: bool = True) -> str:
    key = _norm_merchant(merchant)
    if not key or not options:
        return ""
    allowed = {_norm_merchant(label): label for label in options}
    remembered = allowed.get(_norm_merchant(memory.get(key)))
    if not remembered and memory and (normalized := _history_key(key)) and len(normalized) >= 5:
        prior = {allowed[_norm_merchant(v)] for k, v in memory.items()
                 if _norm_merchant(v) in allowed and _history_key(k) == normalized}
        if len(prior) == 1:
            remembered = prior.pop()
    if remembered and not remembered.casefold().startswith("miscellaneous"):
        return remembered
    if inflight_purchase(key) and (service := _service(key)):
        return service_label(service[0], options)
    if inflight_purchase(key) and (travel := allowed.get("miscellaneous travel")):
        # The descriptor alone does not distinguish a meal from an internet pass.
        return _from_evidence(key, [label for label in options if _words(label) in _MEALS]) or travel
    category = _from_evidence(key, options) or remembered
    if category or not fallback:
        return category or ""
    return next((allowed[k] for k in _FALLBACKS if k in allowed), "")


def _service(description: str) -> tuple[str, ...]:
    """A purchased service can contain words for its setting or an included benefit."""
    words = _words(description)
    if (re.search(r"\b(?:in ?flight|inflt|flight)\b", words)
            and re.search(r"\b(?:wi ?fi|internet)\b", words)
            and not re.search(r"\b(?:free|complimentary|ticket|airfare|inclusive|included|router)\b", words)):
        return _INFLIGHT
    if re.search(r"\broom (?:(?:and|with) )?breakfast (?:rate|included|package)\b", words):
        return _LODGING
    return ()


def service_label(service: str, options: list[str]) -> str:
    """Use an exact, unambiguous configured label for the identified purchase."""
    hints = {family[0]: family for family in (_INFLIGHT, _LODGING, _MEALS)}[service]
    for hint in hints:
        labels = {label for label in options if ":" not in label and _words(label) == hint}
        if labels:
            return labels.pop() if len(labels) == 1 else ""
    return ""


def _item_category(description: str, options: list[str]) -> str:
    if hints := _service(description):
        return service_label(hints[0], options)
    # A venue embedded in an item can be a literal Oracle label. A restaurant
    # purchase at a hotel is not evidence of an overnight stay.
    words = _words(description)
    if (re.search(r"\b(?:hotel|resort|inn)\b", words)
            and re.search(r"\b(?:restaurant|cafe|lunch|dinner|entrees?|sandwich(?:es)?|espresso|cappuccino)\b", words)
            and not re.search(r"\b(?:room|stay|rate|included|inclusive|package|nights?|accommodation)\b", words)):
        return service_label("meals", options)
    return _from_evidence(description, options)


def item_expense_type(items: list[dict], options: list[str]) -> str:
    """An itemized purchase can differ from the seller's usual category."""
    return _dominant(items, lambda name: _item_category(name, options))


def _dominant(items: list[dict], classify: Callable[[str], str]) -> str:
    amounts: dict[str, float] = {}
    for item in items:
        category = classify(item["description"])
        if category:
            amounts[category] = amounts.get(category, 0) + abs(item.get("line_total") or 0)
    spend = sum(abs(item.get("line_total") or 0) for item in items)
    for category, amount in amounts.items():
        if amount > spend / 2 or (not spend and len(amounts) == 1):
            return category
    return ""


def bundled_service(items: list[dict]) -> str:
    """Recognize specific packages only when they account for the main purchase."""
    if len(items) > 1 and any(item.get("line_total") is None for item in items):
        return ""
    return _dominant(items, lambda name: hints[0] if (hints := _service(name)) else "")


def compatible_expense_types(items: list[dict], options: list[str]) -> list[str]:
    """Rule out contradictory categories only when the items identify a main purchase.

    Keep unfamiliar portal labels available for interpretation. For example, a
    seller's historical lodging type cannot classify a clearly itemized meal
    just because the portal has no standard meal label.
    """
    if not items:
        return options
    families = {hints[0]: hints for _, hints in _CUES}
    families[_INFLIGHT[0]] = _INFLIGHT
    main = item_expense_type(items, list(families))
    if not main:
        return options
    compatible = set(families[main])
    known = set().union(*families.values())
    allowed = []
    for label in options:
        base = _words(label.split(":", 1)[0].split(" (", 1)[0])
        if main == _INFLIGHT[0] and base in {"miscellaneous supplies", "miscellaneous personnel expense"}:
            continue
        if base in known and base not in compatible and not base.startswith("miscellaneous "):
            continue
        allowed.append(label)
    return allowed


def classify_transactions(
    transactions: list[dict[str, Any]],
    *,
    user_memory: dict[str, str] | None = None,
    llm_suggestions: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """
    Precedence:
    1) user_memory merchant overrides
    2) deterministic rules
    3) optional llm_suggestions
    """
    memory = {_norm_merchant(name): category for name, category in (user_memory or {}).items()}
    llm = dict(llm_suggestions or {})
    out: list[dict[str, Any]] = []
    for txn in transactions:
        txn_id = str(txn.get("line_id") or txn.get("transaction_id") or "").strip()
        merchant_raw = str(txn.get("merchant_name") or txn.get("merchant") or "").strip()
        merchant_key = _norm_merchant(merchant_raw)
        if merchant_key in memory:
            out.append(
                {
                    "transaction_id": txn_id,
                    "type": memory[merchant_key],
                    "confidence": 0.95,
                    "justification": "Previously confirmed user mapping for this merchant.",
                    "source": "user",
                }
            )
            continue

        rule_type = _from_evidence(merchant_raw, ["Transportation", "Lodging", "Airfare", "Meals"])
        if rule_type:
            out.append(
                {
                    "transaction_id": txn_id,
                    "type": rule_type,
                    "confidence": 0.90,
                    "justification": f"Rule-based mapping matched merchant pattern for '{merchant_raw}'.",
                    "source": "rule",
                }
            )
            continue

        llm_pick = llm.get(txn_id) or {}
        llm_type = str(llm_pick.get("type") or "").strip()
        if llm_type:
            out.append(
                {
                    "transaction_id": txn_id,
                    "type": llm_type,
                    "confidence": float(llm_pick.get("confidence") or 0.65),
                    "justification": str(llm_pick.get("justification") or "LLM suggested category from merchant context."),
                    "source": "llm",
                }
            )
            continue

        out.append(
            {
                "transaction_id": txn_id,
                "type": "Uncategorized",
                "confidence": 0.2,
                "justification": "No deterministic rule or user mapping available.",
                "source": "llm",
            }
        )
    return out
