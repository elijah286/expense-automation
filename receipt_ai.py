"""Provider settings and the Gemini transport for receipt AI."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import quote

import httpx


ReceiptAIProvider = Literal["openai", "gemini"]
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"


@dataclass(frozen=True)
class ReceiptAIConfig:
    provider: ReceiptAIProvider
    model: str
    api_key: str = field(repr=False)

    @property
    def label(self) -> str:
        return "Gemini" if self.provider == "gemini" else "OpenAI"

    @property
    def missing_key_message(self) -> str:
        return f"Add a {self.label} API key in Settings to use it for receipt AI."


def request_gemini_json(
    *,
    api_key: str,
    model: str,
    prompt: str,
    inline_document: tuple[str, str] | None = None,
) -> str:
    parts: list[dict[str, str | dict[str, str]]] = [{"text": prompt}]
    if inline_document is not None:
        mime_type, encoded = inline_document
        parts.append({"inlineData": {"mimeType": mime_type, "data": encoded}})
    try:
        response = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model, safe='')}:generateContent",
            headers={"x-goog-api-key": api_key},
            json={
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"responseMimeType": "application/json"},
            },
            timeout=httpx.Timeout(600.0, connect=30.0, pool=60.0),
        )
    except httpx.RequestError as exc:
        raise RuntimeError(f"Gemini API unreachable: network request failed ({type(exc).__name__}).") from None
    if response.status_code in (401, 403):
        raise RuntimeError(f"Gemini denied access (HTTP {response.status_code}). Check your API key in Settings.")
    if response.status_code == 429:
        raise RuntimeError("Gemini quota or rate limit reached. Check your Google AI Studio usage and try again.")
    if response.status_code == 413:
        raise RuntimeError("This receipt is too large for Gemini. Try a smaller copy or select OpenAI in Settings.")
    if not response.is_success:
        raise RuntimeError(f"Gemini request failed (HTTP {response.status_code}).")

    try:
        candidate = response.json()["candidates"][0]
        if candidate.get("finishReason") != "STOP":
            raise RuntimeError("Gemini did not complete the response.")
        text = "".join(
            part.get("text", "") for part in candidate["content"]["parts"] if not part.get("thought")
        ).strip()
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise RuntimeError("Gemini returned no usable response (the request may have been blocked).") from None
    if not text:
        raise RuntimeError("Gemini returned an empty response.")
    return text
