"""OpenRouter: one key, most models. Any model id OpenRouter lists works,
e.g. openrouter:google/gemini-3.1-flash-lite or openrouter:qwen/qwen2.5-vl-72b-instruct.

Reasoning effort defaults to "low" (`{"effort": "low", "exclude": True}`) with
REASONING_HEADROOM added to `max_tokens` so reasoning tokens never starve the
visible command lines. When configured as "off", `{"enabled": False}` is sent.
Models that require reasoning answer HTTP 400 "Reasoning is mandatory"; then the
request is retried once with "low" effort and remembered for later turns.
Models that reject the `reasoning` parameter with HTTP 400 retry once without
it and remember that as well.
"""

from __future__ import annotations

import logging
from typing import AsyncIterator, Sequence

from .base import Frame, Message, ProviderError, ToolSpec
from .openai_compatible import OpenAICompatibleProvider

log = logging.getLogger(__name__)

# Reasoning tokens a model may spend at low/medium effort on top of the turn's
# own max_tokens. Billed only when used.
REASONING_HEADROOM = 2048
MANDATORY_REASONING = {"effort": "low", "exclude": True}


def _normalize_effort(value: str | None) -> str:
    raw = str(value or "low").strip().lower()
    if raw in ("off", "none"):
        return "off"
    if raw in ("low", "medium"):
        return raw
    return "low"


def reasoning_mandatory(exc: ProviderError) -> bool:
    """OpenRouter refused `reasoning: {enabled: false}` for this model."""
    text = str(exc)
    return text.startswith("HTTP 400 from ") and "reasoning is mandatory" in text.lower()


def reasoning_unsupported(exc: ProviderError) -> bool:
    """OpenRouter refused the `reasoning` field as unsupported by this model."""
    text = str(exc)
    if not text.startswith("HTTP 400 from "):
        return False
    low = text.lower()
    return "reasoning" in low and "reasoning is mandatory" not in low


class OpenRouterProvider(OpenAICompatibleProvider):
    vendor = "openrouter"
    # Set after OpenRouter said reasoning cannot be disabled for this model.
    reasoning_required = False
    # Set after OpenRouter rejected the reasoning parameter altogether.
    reasoning_unsupported = False

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        *,
        reasoning_effort: str = "low",
    ):
        super().__init__(model, api_key, base_url)
        self.reasoning_effort = _normalize_effort(reasoning_effort)

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError("no OpenRouter API key (set OPENROUTER_API_KEY)")
        h = super().headers()
        h["x-title"] = "Freefall"
        return h

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        if self.reasoning_unsupported:
            p = super().payload(messages, images, max_tokens)
        elif self.reasoning_required and self.reasoning_effort == "off":
            p = super().payload(messages, images, max_tokens + REASONING_HEADROOM)
            p["reasoning"] = dict(MANDATORY_REASONING)
        elif self.reasoning_effort == "off":
            p = super().payload(messages, images, max_tokens)
            p["reasoning"] = {"enabled": False}
        else:
            p = super().payload(messages, images, max_tokens + REASONING_HEADROOM)
            p["reasoning"] = {"effort": self.reasoning_effort, "exclude": True}
        p["usage"] = {"include": True}
        return p

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        try:
            async for text in super().stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                yield text
            return
        except ProviderError as exc:
            # An HTTP 400 comes before any text, so nothing was yielded yet.
            if not self.reasoning_required and reasoning_mandatory(exc):
                self.reasoning_required = True
                log.warning(
                    "openrouter: %s refused reasoning off; asking once more with low reasoning effort",
                    self.model,
                )
            elif not self.reasoning_unsupported and reasoning_unsupported(exc):
                self.reasoning_unsupported = True
                log.warning(
                    "openrouter: %s rejected reasoning parameter; retrying once without it",
                    self.model,
                )
            else:
                raise
        async for text in super().stream(messages, images=images, tools=tools, max_tokens=max_tokens):
            yield text


async def list_models(base_url: str = "https://openrouter.ai/api/v1") -> list[dict]:
    """Public model list (no key needed)."""
    from ._http import _safe_error_text, client

    url = f"{base_url}/models"
    resp = await client(base_url).get(url)
    if resp.status_code >= 400:
        raise ProviderError(f"HTTP {resp.status_code} from openrouter: {_safe_error_text(resp.content)}")
    try:
        data = resp.json()
    except ValueError:
        raise ProviderError("invalid JSON from openrouter") from None
    if not isinstance(data, dict):
        raise ProviderError("unexpected response from openrouter")
    models = data.get("data", [])
    return models if isinstance(models, list) else []


def create(model: str, config) -> OpenRouterProvider:
    return OpenRouterProvider(
        model,
        config.api_key("openrouter"),
        config.base_url("openrouter"),
        reasoning_effort=getattr(config, "reasoning_effort", "low"),
    )
