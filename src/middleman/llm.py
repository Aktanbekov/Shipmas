"""Thin wrapper around the Claude API for structured (Pydantic) outputs."""

from __future__ import annotations

import base64
from functools import lru_cache
from typing import Any, TypeVar

import anthropic
from pydantic import BaseModel

from middleman import costs
from middleman.config import get_secrets, get_settings

T = TypeVar("T", bound=BaseModel)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(RuntimeError):
    pass


@lru_cache
def get_client() -> anthropic.Anthropic:
    key = get_secrets().anthropic_api_key
    # Without a key the SDK resolves credentials itself (env var or `ant auth login` profile).
    return anthropic.Anthropic(api_key=key, max_retries=3) if key else anthropic.Anthropic(max_retries=3)


def image_block(jpeg_bytes: bytes) -> dict[str, Any]:
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.standard_b64encode(jpeg_bytes).decode()},
    }


def supports_fallbacks(model: str) -> bool:
    """Haiku has no server-side refusal fallback: a fallback list is rejected, and "default" does nothing."""
    return not model.startswith("claude-haiku")


def structured(
    *,
    system: str,
    content: list[dict[str, Any]] | str,
    output_model: type[T],
    effort: str = "high",
    max_tokens: int = 16000,
    purpose: str = "",
    generation_id: int | None = None,
    model: str | None = None,
    client: anthropic.Anthropic | None = None,
) -> T:
    """Ask Claude (`model`, the main model by default) for an answer that validates against `output_model`.

    Uses server-side refusal fallbacks where the model has them and records the token cost in the ledger.
    """
    settings = get_settings().llm
    model = model or settings.model
    client = client or get_client()
    extra: dict[str, Any] = {"betas": [FALLBACK_BETA], "fallbacks": "default"} if supports_fallbacks(model) else {}
    response = client.beta.messages.parse(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": content}],
        output_format=output_model,
        output_config={"effort": effort},
        **extra,
    )

    usage = response.usage
    price_in, price_out = settings.prices(model)
    usd = (usage.input_tokens or 0) / 1e6 * price_in + (usage.output_tokens or 0) / 1e6 * price_out
    costs.record("anthropic", usd, purpose or output_model.__name__, generation_id)

    if response.stop_reason == "refusal":
        details = getattr(response, "stop_details", None)
        raise LLMError(f"Claude declined the request ({purpose}): {details}")
    if response.stop_reason == "max_tokens":
        raise LLMError(f"Claude ran out of output tokens ({purpose}); raise max_tokens")

    parsed = response.parsed_output
    if parsed is None:
        raise LLMError(f"Claude returned no parsable output ({purpose}); stop_reason={response.stop_reason}")
    return parsed
