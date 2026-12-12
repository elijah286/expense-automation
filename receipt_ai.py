"""Shared configuration, translation guidance, and structured output for receipt AI."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal

if TYPE_CHECKING:
    from openai.types.responses import ResponseTextConfigParam


DEFAULT_OPENAI_MODEL = "gpt-4.1-mini"
ReceiptMode = Literal["openai", "local"]

SCAN_TRANSLATION_INSTRUCTIONS = (
    "Keep the original wording as printed, even when it is not English. "
    "Translate non-English text faithfully into English in its companion field. "
    "Use a known English name or transliterate names; do not guess a different merchant or omit branch details. "
    "Do not change numbers or currency codes. Use null when the original is missing, already in English, "
    "or cannot be reliably translated."
)


def english_translation(original: object, english: object) -> str:
    if isinstance(original, str) and original.strip() and isinstance(english, str):
        translated = english.strip()
        if translated.casefold().split() != original.casefold().split():
            return translated
    return ""


def receipt_scan_conflicts(receipt: Mapping[str, object]) -> list[str]:
    return [label for key, label in (
        ("total_amount_conflict", "total"), ("currency_conflict", "currency"),
        ("card_charge_conflict", "card payments"),
    ) if receipt.get(key) is True]


@dataclass(frozen=True)
class ReceiptAIConfig:
    model: str
    api_key: str = field(repr=False)
    mode: ReceiptMode = "openai"
    generate_rich_descriptions: bool = False
    missing_key_message: ClassVar[str] = "Add an OpenAI API key in Settings to use receipt AI."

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
    "(such as Fare charged or Tip charged). Omit card numbers and references. A tip shown in the total, "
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
