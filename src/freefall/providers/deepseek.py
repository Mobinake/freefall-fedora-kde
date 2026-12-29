"""DeepSeek Chat Completions (OpenAI format), streamed.

`deepseek:deepseek-flash` always names the newest Flash model, which reads
images. `deepseek-v4-pro` is text only, so it cannot plan from the screen."""

from __future__ import annotations

import logging
from typing import AsyncIterator, Sequence

from ..commands import NORM1000
from .base import Frame, Message, ProviderError, ToolSpec
from .openai_compatible import OpenAICompatibleProvider

log = logging.getLogger(__name__)

# Thinking tokens count against max_tokens; reserve room when thinking is enabled.
THINKING_HEADROOM = 2048


def _normalize_effort(value: str | None) -> str:
    raw = str(value or "low").strip().lower()
    if raw in ("off", "none"):
        return "off"
    if raw in ("low", "medium"):
        return raw
    return "low"


def is_thinking_unsupported(exc: ProviderError) -> bool:
    """True when an HTTP 400 indicates the endpoint rejected the `thinking` field."""
    text = str(exc)
    if not text.startswith("HTTP 400 from "):
        return False
    low = text.lower()
    return "think" in low or "unknown parameter" in low or "not support" in low


class DeepSeekProvider(OpenAICompatibleProvider):
    vendor = "deepseek"
    thinking_unsupported = False

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        *,
        reasoning_effort: str = "low",
    ):
        # Asked for pixels, deepseek-flash often misses vertically; on the
        # 0-1000 grid it lands on the target.
        super().__init__(model, api_key, base_url, coordinate_space=NORM1000)
        self.reasoning_effort = _normalize_effort(reasoning_effort)

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError("no DeepSeek API key (set DEEPSEEK_API_KEY)")
        return super().headers()

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        if self.thinking_unsupported:
            return super().payload(messages, images, max_tokens)
        if self.reasoning_effort == "off":
            p = super().payload(messages, images, max_tokens)
            p["thinking"] = {"type": "disabled"}
            return p
        p = super().payload(messages, images, max_tokens + THINKING_HEADROOM)
        p["thinking"] = {"type": "enabled"}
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
            if self.thinking_unsupported or not is_thinking_unsupported(exc):
                raise
        self.thinking_unsupported = True
        log.warning("deepseek: %s rejected thinking parameter; retrying once without it", self.model)
        async for text in super().stream(messages, images=images, tools=tools, max_tokens=max_tokens):
            yield text


def create(model: str, config) -> DeepSeekProvider:
    return DeepSeekProvider(
        model,
        config.api_key("deepseek"),
        config.base_url("deepseek"),
        reasoning_effort=getattr(config, "reasoning_effort", "low"),
    )
