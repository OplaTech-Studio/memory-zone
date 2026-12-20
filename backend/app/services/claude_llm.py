"""Native Claude (Anthropic SDK) client for graphiti.

Why not graphiti's own ``AnthropicClient`` or the OpenAI-compatible endpoint:

* Anthropic's OpenAI compatibility layer only accepts ``json_schema`` with ``strict: true`` and
  answers 400 to ``json_object``, which is what ``OpenAIGenericClient`` sends.
* ``AnthropicClient`` forces a tool via ``tool_choice`` and sends ``temperature``; current
  Claude models answer 400 to both.

So this client implements only ``_generate_response`` and leaves schema-in-prompt, language
instructions and tenacity retries to graphiti's ``LLMClient``. Imported lazily by
``init_graphiti`` only when ``LLM_PROVIDER=anthropic``.

Hard rule: never send ``temperature``, ``top_p``, ``top_k``, an assistant prefill, a forced
``tool_choice`` or a ``thinking`` block. Structured output goes through ``output_config.format``.
"""

import json
import logging
import re
import typing
from collections.abc import Callable

import anthropic
from graphiti_core.llm_client.client import LLMClient
from graphiti_core.llm_client.config import DEFAULT_MAX_TOKENS, LLMConfig, ModelSize
from graphiti_core.llm_client.errors import EmptyResponseError, RateLimitError, RefusalError
from graphiti_core.prompts.models import Message
from pydantic import BaseModel

from app.config import settings

logger = logging.getLogger(__name__)

# Beta header that enables the server-side ``fallbacks`` parameter (scalar "default" form).
REFUSAL_FALLBACK_BETA = "server-side-fallback-2026-07-01"

_FENCE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)


class ClaudeRefusalError(RefusalError):
    """The model declined (``stop_reason == "refusal"``). Never retried: it would decline again."""

    def __init__(self, message: str, category: str | None = None):
        self.category = category
        super().__init__(message)


class ClaudeMaxTokensError(Exception):
    """The reply hit max_tokens (thinking tokens count), so the JSON is cut off. Not retried."""


def build_anthropic_client(base_url: str | None, api_key: str) -> anthropic.AsyncAnthropic:
    """An AsyncAnthropic with a bounded timeout and explicit credentials.

    ``anthropic.Timeout`` rather than ``httpx.Timeout``: the SDK runs on httpx2, whose timeout
    type is not httpx's. api_key/base_url are passed explicitly because pydantic-settings does
    not export ``.env`` lines to ``os.environ``, which is where the SDK would look.
    """
    return anthropic.AsyncAnthropic(
        api_key=api_key,
        base_url=base_url,
        timeout=anthropic.Timeout(
            settings.llm_timeout_seconds, connect=settings.llm_connect_timeout_seconds
        ),
        max_retries=settings.llm_max_retries,
    )


def _strip_fence(text: str) -> str:
    m = _FENCE.match(text)
    return m.group(1) if m else text


class ClaudeClient(LLMClient):
    """graphiti ``LLMClient`` over the native Messages API with structured outputs."""

    def __init__(self, config: LLMConfig, client: typing.Any, cache: bool = False):
        super().__init__(config, cache)
        self.client = client
        # Called as usage_hook(model, prompt_tokens, completion_tokens); wired by init_graphiti
        # to graphiti_service.record_token_usage.
        self.usage_hook: Callable[[str, int, int], None] | None = None

    def _model_for(self, model_size: ModelSize) -> str:
        if model_size == ModelSize.small and self.small_model:
            return self.small_model
        return self.model or ""

    def build_request(
        self,
        messages: list[Message],
        response_model: type[BaseModel] | None,
        max_tokens: int,
        model_size: ModelSize,
    ) -> dict[str, typing.Any]:
        """The exact kwargs for messages.create. Shared with the startup probe."""
        system_parts = [m.content for m in messages if m.role == "system"]
        turns = [{"role": "user", "content": m.content} for m in messages if m.role != "system"]
        if not turns:
            # The API needs at least one user turn; a system-only call becomes a plain request.
            turns = [{"role": "user", "content": "\n".join(system_parts) or "Respond."}]
            system_parts = []

        req: dict[str, typing.Any] = {
            "model": self._model_for(model_size),
            # max_tokens includes thinking tokens, so never go below the configured budget.
            "max_tokens": max(max_tokens or 0, settings.claude_max_output_tokens),
            "messages": turns,
        }
        if system_parts:
            req["system"] = "\n".join(system_parts)

        output_config: dict[str, typing.Any] = {}
        if response_model is not None:
            output_config["format"] = {
                "type": "json_schema",
                "schema": anthropic.transform_schema(response_model.model_json_schema()),
            }
        if settings.llm_effort:
            output_config["effort"] = settings.llm_effort
        if output_config:
            req["output_config"] = output_config
        return req

    def _record_usage(self, response: typing.Any, model: str) -> None:
        usage = getattr(response, "usage", None)
        if usage is None or self.usage_hook is None:
            return
        prompt = (
            (getattr(usage, "input_tokens", 0) or 0)
            + (getattr(usage, "cache_read_input_tokens", 0) or 0)
            + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
        )
        completion = getattr(usage, "output_tokens", 0) or 0
        try:
            self.usage_hook(model, prompt, completion)
        except Exception:
            logger.exception("Token accounting failed")

    async def _generate_response(
        self,
        messages: list[Message],
        response_model: type[BaseModel] | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        model_size: ModelSize = ModelSize.medium,
    ) -> dict[str, typing.Any]:
        req = self.build_request(messages, response_model, max_tokens, model_size)
        try:
            if settings.claude_refusal_fallback:
                response = await self.client.beta.messages.create(
                    **req, betas=[REFUSAL_FALLBACK_BETA], fallbacks="default"
                )
            else:
                response = await self.client.messages.create(**req)
        except anthropic.RateLimitError as e:
            raise RateLimitError(f"Anthropic rate limit: {e}") from e

        self._record_usage(response, req["model"])

        stop_reason = getattr(response, "stop_reason", None)
        if stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            explanation = getattr(details, "explanation", None)
            raise ClaudeRefusalError(
                f"Claude refused the request (category: {category or 'unknown'})"
                + (f": {explanation}" if explanation else ""),
                category,
            )
        if stop_reason == "max_tokens":
            raise ClaudeMaxTokensError(
                f"Claude hit max_tokens={req['max_tokens']} before finishing the reply (thinking "
                "tokens count toward it). Raise CLAUDE_MAX_OUTPUT_TOKENS."
            )

        text = "".join(
            b.text for b in (getattr(response, "content", None) or []) if getattr(b, "type", None) == "text"
        ).strip()
        if not text:
            raise EmptyResponseError("Claude returned no text content")
        return json.loads(_strip_fence(text))
