"""Shared OpenAI configuration and structured output format for receipt AI."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from openai.types.responses import ResponseTextConfigParam


DEFAULT_OPENAI_MODEL = "gpt-4.1-mini"


@dataclass(frozen=True)
class ReceiptAIConfig:
    model: str
    api_key: str = field(repr=False)
    label: ClassVar[str] = "OpenAI"
    missing_key_message: ClassVar[str] = "Add an OpenAI API key in Settings to use receipt AI."


def json_object_schema(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def structured_json_format(name: str, properties: dict[str, Any]) -> ResponseTextConfigParam:
    return {
        "format": {
            "type": "json_schema",
            "name": name,
            "strict": True,
            "schema": json_object_schema(properties),
        },
    }
