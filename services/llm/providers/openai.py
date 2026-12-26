"""OpenAI provider (SCRUM-526).

Reuses the OpenAI-compatible HTTP client of ``LocalLLMProvider``: same
payloads, streaming parser, ``TokenUsage``, error mapping and retries. What it
adds: an API key is required, error bodies are never quoted (they can echo
part of the key), streamed responses ask for usage, JSON schemas are sent
non-strict, a reasoning effort replaces the temperature, and every call passes
through the outbound filter (``services.llm.outbound``) so client text is
redacted before it leaves.
"""

import asyncio
import logging
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from typing import Any

from services.llm.exceptions import LLMConfigurationError
from services.llm.models import (
    LLMMessage,
    LLMParameters,
    LLMResponse,
    LLMStreamChunk,
)
from services.llm.outbound import check_outbound_ready, prepare_outbound
from services.llm.providers.local import LocalLLMProvider

DEFAULT_OPENAI_API_BASE = "https://api.openai.com"

logger = logging.getLogger(__name__)


class OpenAIProvider(LocalLLMProvider):
    _label = "OpenAI"
    _error_detail = False

    def __init__(
        self,
        model_name: str | None,
        api_key: str | None,
        api_base: str = DEFAULT_OPENAI_API_BASE,
        timeout: float = 30.0,
        max_attempts: int = 3,
        retry_backoff: float = 0.5,
        allow_unredacted: bool = False,
        total_deadline: float = 60.0,
        reasoning_effort: str | None = None,
    ) -> None:
        if not api_key:
            raise LLMConfigurationError(
                "OPENAI_API_KEY is required when LLM_PROVIDER=openai"
            )
        if not model_name or not model_name.strip():
            raise LLMConfigurationError(
                "OPENAI_MODEL is required when LLM_PROVIDER=openai"
            )
        check_outbound_ready(allow_unredacted=allow_unredacted)
        super().__init__(
            model_name=model_name.strip(),
            api_base=api_base,
            api_key=api_key,
            # One attempt never outlives the whole call.
            timeout=min(timeout, total_deadline),
            provider_name="openai",
            max_attempts=max_attempts,
            retry_backoff=retry_backoff,
            total_deadline=total_deadline,
        )
        self.allow_unredacted = allow_unredacted
        self.reasoning_effort = reasoning_effort

    def __repr__(self) -> str:  # never show the key
        return f"OpenAIProvider(model={self._model_name!r}, api_base={self.api_base!r})"

    def _build_payload(
        self,
        messages: list[LLMMessage],
        parameters: LLMParameters | None = None,
    ) -> dict[str, Any]:
        payload = super()._build_payload(messages, parameters)
        # Newer OpenAI models reject max_tokens.
        if "max_tokens" in payload:
            payload["max_completion_tokens"] = payload.pop("max_tokens")
        if self.reasoning_effort:
            # Reasoning models can refuse any sampling value but the default.
            payload["reasoning_effort"] = self.reasoning_effort
            payload.pop("temperature", None)
            payload.pop("top_p", None)
        # Strict mode refuses schemas with optional fields, and ours have them.
        # Without it the schema is a hint; services.llm.structured and the chat's
        # stream parser validate every reply anyway. Copied: the caller owns it.
        response_format = payload.get("response_format")
        if response_format and response_format.get("type") == "json_schema":
            payload["response_format"] = {
                **response_format,
                "json_schema": {**response_format["json_schema"], "strict": False},
            }
        return payload

    def _build_request(self, payload: dict[str, Any], stream: bool = False):
        if stream:
            payload["stream_options"] = {"include_usage": True}
        return super()._build_request(payload, stream=stream)

    async def health_check(self) -> bool:
        """The key works and this model exists: a retired one fails here. A 403
        is not a failure: a restricted key can be allowed to chat but not to read
        models, so the model is then assumed to work and the log says so."""

        def _check() -> bool:
            model = urllib.parse.quote(self._model_name, safe="")
            try:
                req = urllib.request.Request(
                    self._api_url(f"models/{model}"), headers=self._auth_headers()
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.status == 200
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code != 403:
                    return False
                logger.warning(
                    "OpenAI health check: the key may not read models (403), so "
                    "the model was not verified. Give it the Models: Read permission."
                )
                return True
            except Exception:  # like the local check: any error is a "no"
                return False

        return await asyncio.to_thread(_check)

    def generate(
        self,
        messages: list[LLMMessage],
        parameters: LLMParameters | None = None,
    ) -> LLMResponse:
        self.validate_messages(messages)
        call = prepare_outbound(messages, allow_unredacted=self.allow_unredacted)
        response = super().generate(call.messages, parameters)
        return response.model_copy(update={"content": call.restore(response.content)})

    def stream(
        self,
        messages: list[LLMMessage],
        parameters: LLMParameters | None = None,
    ) -> Iterator[LLMStreamChunk]:
        self.validate_messages(messages)
        call = prepare_outbound(messages, allow_unredacted=self.allow_unredacted)
        chunks = super().stream(call.messages, parameters)
        last: list[LLMStreamChunk] = []

        def deltas() -> Iterator[str]:
            for chunk in chunks:
                if chunk.is_complete:
                    last.append(chunk)
                    return
                yield chunk.delta

        try:
            for text in call.restore_stream(deltas()):
                if text:
                    yield LLMStreamChunk(delta=text, is_complete=False)
        finally:
            chunks.close()
        yield last[0] if last else LLMStreamChunk(delta="", is_complete=True)
