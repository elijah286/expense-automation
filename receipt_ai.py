"""Shared configuration, translation guidance, and structured output for receipt AI."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal

if TYPE_CHECKING:
    from openai.types.responses import ResponseTextConfigParam


DEFAULT_OPENAI_MODEL = "gpt-4.1-mini"
ReceiptMode = Literal["openai", "local"]
DEFAULT_RECEIPT_MODE: ReceiptMode = "openai"

SCAN_TRANSLATION_INSTRUCTIONS = (
    "Keep the original wording as printed, even when it is not English. "
    "Translate non-English text faithfully into English in its companion field. "
    "Use a known English name or transliterate names; do not guess a different merchant or omit branch details. "
    "Do not change numbers or currency codes. Use null when the original is missing, already in English, "
    "or cannot be reliably translated."
)
TRIP_MILES_PROMPT = (
    "For a single-trip mileage record, copy the printed trip date and put the distance in trip_miles only if "
    "explicitly stated in miles. Do not infer distance from an odometer, rate, or cost. Otherwise use null. "
)


def recorded_trip_miles(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 999999999:
        return float(value)
    return None


def english_translation(original: object, english: object) -> str:
    if isinstance(original, str) and original.strip() and isinstance(english, str):
        translated = english.strip()
        if translated.casefold().split() != original.casefold().split():
            return translated
    return ""


def receipt_scan_conflicts(receipt: Mapping[str, object]) -> list[str]:
    return [label for key, label in (
        ("total_amount_conflict", "total"), ("currency_conflict", "currency"),
        ("card_charge_conflict", "card payments"), ("incomplete_pages", "page verification"),
    ) if receipt.get(key) is True]


@dataclass(frozen=True)
class ReceiptAIPreferences:
    default_mode: ReceiptMode | None
    ask_every_time: bool


@dataclass(frozen=True)
class ReceiptAIConfig:
    model: str
    api_key: str = field(repr=False)
    mode: ReceiptMode = "openai"
    missing_key_message: ClassVar[str] = "Add an OpenAI API key in Settings to use OpenAI for receipt AI."

    @property
    def label(self) -> str:
        return "this device" if self.mode == "local" else "OpenAI"


def json_object_schema(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


CARD_PAYMENTS_SCHEMA = {
    "type": "array", "items": json_object_schema({
        "amount": {"type": "number"},
        "currency": {"type": "string"},
        "label": {"type": "string"},
    }),
}
CARD_PAYMENTS_PROMPT = (
    "Set card_payments to [] unless the receipt explicitly documents two to four separate, completed card "
    "payments in the same currency. For each, copy the amount, ISO currency, and short printed payment label "
    "(such as Fare charged or Tip charged). If both labels are present, copy both rows into card_payments. Omit card numbers and references. A tip shown in the total, "
    "item prices, split tender estimates, pre-tip authorizations, and currency conversions are not separate payments. "
)


def structured_json_format(name: str, properties: dict[str, Any]) -> ResponseTextConfigParam:
    return {
        "format": {
            "type": "json_schema",
            "name": name,
            "strict": True,
            "schema": json_object_schema(properties),
        },
    }


PURCHASE_ITEMS_SCHEMA = {
    "type": "array", "items": json_object_schema({
        "description": {"type": "string"},
        "quantity": {"type": ["number", "null"]},
        "unit_price": {"type": ["number", "null"]},
        "line_total": {"type": ["number", "null"]},
        "currency": {"type": ["string", "null"]},
    }),
}
PURCHASE_ITEMS_PROMPT = (
    "In purchased_items transcribe actual goods or services in order, one row per printed item. "
    "Preserve original descriptions and repeated items. Copy quantity, unit_price and line_total only "
    "where shown. Use null for missing values or currency inherited from the receipt. Never calculate prices. "
    "Exclude subtotals, tax, tips, payments, personal identifiers and account details. Use [] if none. "
)


def purchased_items(rows: object) -> list[dict]:
    """Keep original merchandise separate from the settlement evidence."""
    if not isinstance(rows, list):
        return []
    items = []
    for row in rows[:100]:
        if not isinstance(row, dict) or not isinstance(row.get("description"), str):
            continue
        if not (description := " ".join(row["description"].split())[:200]):
            continue
        item = {"description": description}
        for field in ("quantity", "unit_price", "line_total"):
            value = row.get(field)
            if type(value) in (int, float) and -1e12 < value < 1e12:
                item[field] = value
        code = row.get("currency")
        if isinstance(code, str) and len(code.strip()) == 3 and code.strip().isascii() and code.strip().isalpha():
            item["currency"] = code.strip().upper()
        items.append(item)
    return items
