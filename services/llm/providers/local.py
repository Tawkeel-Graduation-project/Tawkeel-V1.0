"""Local LLM provider supporting Ollama and OpenAI-compatible endpoints.

Also the shared OpenAI-compatible HTTP client: ``OpenAIProvider`` subclasses it
(SCRUM-526). Errors are mapped to domain exceptions in one place
(``_map_error``); transient ones (429, 5xx, network, timeout) are retried with
exponential backoff (or the server's ``Retry-After``) up to ``max_attempts``
(1 for a local model by default), within ``total_deadline`` seconds if set.
"""

import asyncio
import contextvars
import email.utils
import http.client
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from typing import Any, TypeVar

from services.llm.exceptions import (
    InvalidPromptError,
    LLMProviderError,
    ModelNotFoundError,
    ProviderAuthError,
    ProviderRateLimitedError,
    ProviderRefusalError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from services.llm.models import (
    LLMMessage,
    LLMParameters,
    LLMResponse,
    LLMStreamChunk,
    TokenUsage,
)
from services.llm.provider import BaseLLMProvider

# A longer list is cut, so it no longer parses and the health check says no.
MAX_MODELS_BYTES = 1_000_000

# Server-sent event lines that carry no data (":" starts a comment).
SSE_OTHER_FIELDS = (":", "event:", "id:", "retry:")

logger = logging.getLogger(__name__)
T = TypeVar("T")


_ZERO_WIDTH_RE = re.compile(
    r"[\u200b-\u200f\u061c\ufeff\u202a-\u202e\u2060\u2066-\u2069]"
)
_POLICY_REFUSAL_CODES = frozenset(
    {"invalid_prompt", "content_filter", "content_policy_violation"}
)


def _policy_refusal_code(raw_body: bytes) -> str | None:
    """Return the provider error code if an HTTP 400 body is a policy refusal."""
    try:
        parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    err = parsed.get("error")
    if not isinstance(err, dict):
        return None
    err_code = err.get("code")
    if isinstance(err_code, str) and err_code.lower() in _POLICY_REFUSAL_CODES:
        return err_code.lower()
    return None


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or isinstance(
        getattr(exc, "reason", None), TimeoutError
    )


def _http_errors_as_resets(call: Callable[[], T]) -> T:
    """``http.client`` errors (IncompleteRead, BadStatusLine) aren't OSErrors:
    a body cut short is retried and reported like a reset connection."""
    try:
        return call()
    except http.client.HTTPException as exc:
        raise ConnectionResetError(type(exc).__name__) from exc


def _is_retryable(exc: OSError) -> bool:
    """429, 5xx and network errors/timeouts; never other 4xx (401, 400, ...)."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return True


def _retry_after(exc: OSError) -> float | None:
    """Seconds asked for by ``Retry-After`` on a 429/503 (seconds or HTTP date)."""
    if not isinstance(exc, urllib.error.HTTPError) or exc.code not in (429, 503):
        return None
    value = (exc.headers.get("Retry-After") if exc.headers else None) or ""
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


class LocalLLMProvider(BaseLLMProvider):
    """Communicates with local Ollama or OpenAI-compatible inference daemons."""

    # How errors name the server, and whether they quote its error body.
    _label = "local LLM provider"
    _error_detail = True
    _policy_refusal_400 = False

    def __init__(
        self,
        model_name: str = "qwen2.5:7b",
        api_base: str = "http://localhost:11434",
        api_key: str | None = None,
        timeout: float = 120.0,
        provider_name: str = "local",
        max_attempts: int = 1,
        retry_backoff: float = 0.5,
        total_deadline: float | None = None,
    ) -> None:
        self._model_name = model_name
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._provider_name = provider_name
        self.max_attempts = max(1, max_attempts)
        self.retry_backoff = retry_backoff
        self.total_deadline = total_deadline

    @property
    def name(self) -> str:
        return self._provider_name

    @property
    def model_name(self) -> str:
        return self._model_name

    def _api_url(self, path: str) -> str:
        """``path`` under ``/v1``; the configured base may already end with it."""
        base = self.api_base
        return f"{base}/{path}" if base.endswith("/v1") else f"{base}/v1/{path}"

    def _chat_url(self) -> str:
        return self._api_url("chat/completions")

    def _auth_headers(self) -> dict[str, str]:
        headers = {"User-Agent": "Tawkeel-LLM-Local/1.0"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _build_request(
        self, payload: dict[str, Any], stream: bool = False
    ) -> urllib.request.Request:
        payload["stream"] = stream
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            **self._auth_headers(),
        }
        return urllib.request.Request(
            self._chat_url(), data=data, headers=headers, method="POST"
        )

    def _map_error(self, exc: OSError) -> LLMProviderError | InvalidPromptError:
        """The domain exception for an HTTP or network failure."""
        if isinstance(exc, urllib.error.HTTPError):
            code = exc.code
            if code == 404:
                return ModelNotFoundError(
                    f"Model '{self._model_name}' not found at "
                    f"{self.api_base} (HTTP 404)"
                )
            if code in (401, 403):
                return ProviderAuthError(
                    f"{self._label} rejected the credentials (HTTP {code})"
                )
            if code == 429:
                return ProviderRateLimitedError(f"{self._label}: HTTP 429")
            if code == 400:
                try:
                    raw_body = exc.read(8192)
                except OSError:
                    raw_body = b""
                if self._policy_refusal_400:
                    refusal_code = _policy_refusal_code(raw_body)
                    if refusal_code is not None:
                        return ProviderRefusalError(
                            f"{self._label} refused the prompt ({refusal_code})",
                            billable=False,
                        )
                detail = (
                    f" - {raw_body.decode('utf-8', errors='replace')}"
                    if self._error_detail
                    else ""
                )
                return InvalidPromptError(
                    f"{self._label} error: HTTP {code} {exc.reason}{detail}"
                )
            detail = ""
            if self._error_detail:
                body = exc.read().decode("utf-8", errors="replace")
                detail = f" - {body}"
            message = f"{self._label} error: HTTP {code} {exc.reason}{detail}"
            if code >= 500:
                return ProviderUnavailableError(message)
            return InvalidPromptError(message)  # 400, 422...: the request itself
        if _is_timeout(exc):
            return ProviderTimeoutError(
                f"{self._label} at {self.api_base} timed out after {self.timeout:g}s"
            )
        return ProviderUnavailableError(
            f"Could not connect to {self._label} at {self.api_base}: {exc}"
        )

    def _with_retries(self, call: Callable[[], T]) -> T:
        """Run ``call``; retry transient failures with backoff.

        With ``total_deadline``, a new attempt starts only if it can finish
        (wait + ``timeout``) before the deadline; otherwise the call fails now:
        ``rate_limited`` if the server's Retry-After is the reason, else timeout.
        """
        deadline = (
            time.monotonic() + self.total_deadline
            if self.total_deadline is not None
            else None
        )
        attempt = 1
        while True:
            try:
                return _http_errors_as_resets(call)
            except OSError as exc:  # HTTPError, URLError, timeouts, resets
                error = self._map_error(exc)
                if attempt >= self.max_attempts or not _is_retryable(exc):
                    raise error from exc
                retry_after = _retry_after(exc)
                delay = (
                    retry_after
                    if retry_after is not None
                    else self.retry_backoff * 2 ** (attempt - 1)
                )
                if (
                    deadline is not None
                    and time.monotonic() + delay + self.timeout > deadline
                ):
                    if retry_after is not None:
                        raise ProviderRateLimitedError(
                            f"{self._label}: Retry-After {retry_after:g}s does not "
                            "fit in the deadline"
                        ) from exc
                    raise ProviderTimeoutError(
                        f"{self._label}: no time left for another attempt within "
                        f"{self.total_deadline:g}s"
                    ) from exc
                logger.warning(
                    "%s call failed (%s), retry %d/%d in %.1fs",
                    self._label,
                    type(error).__name__,
                    attempt,
                    self.max_attempts - 1,
                    delay,
                )
                time.sleep(delay)
                attempt += 1

    def _read(self, req: urllib.request.Request) -> bytes:
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read()

    def _build_payload(
        self,
        messages: list[LLMMessage],
        parameters: LLMParameters | None = None,
    ) -> dict[str, Any]:
        self.validate_messages(messages)
        payload: dict[str, Any] = {
            "model": self._model_name,
            "messages": [
                {"role": m.role.value, "content": m.content} for m in messages
            ],
        }
        if parameters:
            if parameters.temperature is not None:
                payload["temperature"] = parameters.temperature
            if parameters.max_tokens is not None:
                payload["max_tokens"] = parameters.max_tokens
            if parameters.top_p is not None:
                payload["top_p"] = parameters.top_p
            if parameters.stop is not None:
                payload["stop"] = parameters.stop
            payload.update(parameters.extra)
        return payload

    def generate(
        self,
        messages: list[LLMMessage],
        parameters: LLMParameters | None = None,
    ) -> LLMResponse:
        payload = self._build_payload(messages, parameters)
        req = self._build_request(payload, stream=False)

        raw = self._with_retries(lambda: self._read(req))
        try:
            body = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise LLMProviderError(
                f"{self._label} returned a malformed (non-JSON) response body"
            ) from exc

        if not isinstance(body, dict):
            raise LLMProviderError(
                f"{self._label} returned an unexpected response body"
            )

        choices = body.get("choices", [])
        if not choices:
            raise LLMProviderError(f"No choices returned from {self._label}")

        choice = choices[0]
        message = choice.get("message") or {}
        refusal = message.get("refusal")
        content = message.get("content")
        finish_reason = choice.get("finish_reason", "stop")
        usage_dict = body.get("usage") or {}
        usage = TokenUsage(
            prompt_tokens=usage_dict.get("prompt_tokens", 0),
            completion_tokens=usage_dict.get("completion_tokens", 0),
            total_tokens=usage_dict.get("total_tokens", 0),
        )
        if refusal and not (content and _ZERO_WIDTH_RE.sub("", content).strip()):
            raise ProviderRefusalError(
                f"{self._label} refused the request",
                usage=(
                    usage
                    if usage.total_tokens
                    or usage.prompt_tokens
                    or usage.completion_tokens
                    else None
                ),
            )
        if content is None:
            content = ""

        return LLMResponse(
            content=content,
            model=body.get("model", self._model_name),
            provider=self.name,
            usage=usage,
            finish_reason=finish_reason,
            raw=body,
        )

    async def agenerate(
        self,
        messages: list[LLMMessage],
        parameters: LLMParameters | None = None,
    ) -> LLMResponse:
        return await asyncio.to_thread(self.generate, messages, parameters)

    def stream(
        self,
        messages: list[LLMMessage],
        parameters: LLMParameters | None = None,
    ) -> Iterator[LLMStreamChunk]:
        payload = self._build_payload(messages, parameters)
        req = self._build_request(payload, stream=True)

        # Only opening the stream is retried: once text was shown, a retry
        # would repeat it.
        resp = self._with_retries(
            lambda: urllib.request.urlopen(req, timeout=self.timeout)
        )

        finish_reason: str | None = None
        usage: TokenUsage | None = None
        has_content = False
        refusal_parts: list[str] = []
        answered = done = False

        with resp:
            for raw_line in self._lines(resp):
                try:
                    line = raw_line.decode("utf-8").strip()
                    if not line or line.startswith(SSE_OTHER_FIELDS):
                        continue
                    data_str = line.removeprefix("data:").strip()
                    if data_str == "[DONE]":
                        done = True
                        break
                    chunk_json = json.loads(data_str)
                    error = chunk_json.get("error")
                    choices = chunk_json.get("choices") or []
                    choice = choices[0] if choices else {}
                    delta = choice.get("delta") or {}
                    content = delta.get("content")
                    refusal = delta.get("refusal") or ""
                    chunk = LLMStreamChunk(delta=content or "", is_complete=False)
                    finish_reason = choice.get("finish_reason") or finish_reason
                    usage_data = chunk_json.get("usage")
                    if usage_data:
                        usage = TokenUsage(
                            prompt_tokens=usage_data.get("prompt_tokens", 0),
                            completion_tokens=usage_data.get("completion_tokens", 0),
                            total_tokens=usage_data.get("total_tokens", 0),
                        )
                except (ValueError, TypeError, AttributeError, LookupError) as exc:
                    # Skipping it would lose text without anyone knowing.
                    raise ProviderUnavailableError(
                        f"{self._label} sent a malformed stream event"
                    ) from exc

                if error is not None:  # Ollama still sends [DONE] after one
                    raise ProviderUnavailableError(
                        f"{self._label} reported an error in the stream"
                    )
                answered = answered or bool(choices)
                if refusal:
                    refusal_parts.append(refusal)
                if chunk.delta:
                    if _ZERO_WIDTH_RE.sub("", chunk.delta).strip():
                        has_content = True
                    yield chunk

        # A dropped connection can look like a normal end of the body, so only
        # the server's own end marker makes the answer a complete one.
        if not answered:
            raise ProviderUnavailableError(f"No choices streamed from {self._label}")
        if not done and finish_reason is None:
            raise ProviderUnavailableError(f"{self._label} stream ended early")

        if refusal_parts and not has_content:
            reported_usage = (
                usage
                if usage is not None
                and (
                    usage.prompt_tokens or usage.completion_tokens or usage.total_tokens
                )
                else None
            )
            raise ProviderRefusalError(
                f"{self._label} refused the request",
                usage=reported_usage,
            )

        yield LLMStreamChunk(
            delta="",
            is_complete=True,
            finish_reason=finish_reason or "stop",
            usage=usage,
        )

    def _lines(self, resp: Any) -> Iterator[bytes]:
        """The response lines; a broken connection becomes a domain error."""
        try:
            yield from resp
        except OSError as exc:
            raise self._map_error(exc) from exc
        except http.client.HTTPException as exc:  # e.g. IncompleteRead
            raise ProviderUnavailableError(
                f"{self._label} stream was cut short ({type(exc).__name__})"
            ) from exc

    async def astream(
        self,
        messages: list[LLMMessage],
        parameters: LLMParameters | None = None,
    ) -> AsyncIterator[LLMStreamChunk]:
        queue: asyncio.Queue[LLMStreamChunk | Exception | None] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        # Set when the caller stops reading: the worker then closes the HTTP
        # response, which makes the model server stop generating.
        stop = threading.Event()

        def _put(item: LLMStreamChunk | Exception | None) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, item)

        def _worker() -> None:
            chunks = self.stream(messages, parameters)
            try:
                for chunk in chunks:
                    if stop.is_set():
                        break
                    _put(chunk)
            except Exception as exc:
                _put(exc)
            finally:
                chunks.close()
                _put(None)

        worker_task = loop.run_in_executor(
            None, contextvars.copy_context().run, _worker
        )

        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            stop.set()
            await worker_task

    async def health_check(self) -> bool:
        """The server lists the configured model. A server that is up without it
        can't answer, so there is no fallback to the bare URL."""

        def _check() -> bool:
            try:
                req = urllib.request.Request(
                    self._api_url("models"), headers=self._auth_headers()
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    answer = json.loads(resp.read(MAX_MODELS_BYTES))
                listed = {model["id"] for model in answer["data"]}
            except Exception:
                return False
            # Ollama lists "qwen2.5" as "qwen2.5:latest".
            return bool(listed & {self._model_name, f"{self._model_name}:latest"})

        return await asyncio.to_thread(_check)
