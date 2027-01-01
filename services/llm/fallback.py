"""Fall back to the local model when the online one can't answer (SCRUM-487).

With ``LLM_PROVIDER=openai`` and ``LLM_FALLBACK_PROVIDER=local``, the factory
builds ``FallbackProvider(metered openai, metered local)``. Every caller (chat,
stream, intake, case summary) gets it from ``get_llm_provider``; each attempt
records its own usage row (the local one costs 0).

Falls back on (``should_fall_back``): the provider unavailable / 5xx, a
malformed or empty response, or one cut short, a
timeout or the total deadline, OpenAI rate limiting (429), the team's monthly
budget (``budget_exceeded``), the outbound filter blocking the call
(redaction failed), and auth/configuration errors at call time (logged as
errors). Never on: the user's daily limit (``user_limit_reached``), an
invalid request, a provider safety refusal (``ProviderRefusalError``), or
our own validation errors; those reach the caller unchanged.

The local model gets the caller's original messages: redaction happens inside
``OpenAIProvider`` (``services.llm.outbound``), so nothing redacted or
restored ever reaches the fallback. That is why it must be on this machine or
a private network: the factory builds no fallback, and the settings refuse to
start, unless ``LLM_API_BASE`` passes ``is_private_base``.

A stream falls back only if the primary fails before its first chunk; after
that the error is raised as before, so one answer never mixes two models. The
breaker still counts that failure, and a stream is a success only once it ends:
with ``[DONE]`` or a finish reason, since a dropped connection can look like a
normal end. The chat then fails that answer and gives the credit back.

Circuit breaker (in memory, one per process, shared by every request): after
``threshold`` consecutive primary failures within ``window`` seconds, the
primary is skipped for ``cooldown`` seconds, then one call probes it (the
others keep using the fallback); a success closes the breaker, a failure
opens it again. ``budget_exceeded`` opens it at once: each probe is refused by
the Meter before anything is sent, so it stays open until the Cairo month
ends or the budget is raised. A blocked outbound filter falls back but is not
counted: it is about one call's text, not the provider's health.

Callers learn about it with ``track_degraded()``: the answer came from the
fallback when its ``used`` is true.
"""

from __future__ import annotations

import ipaddress
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import urlsplit

from services.llm.exceptions import (
    BudgetExceededError,
    InvalidPromptError,
    LLMConfigurationError,
    LLMProviderError,
    ModelNotFoundError,
    OutboundBlockedError,
    ProviderRefusalError,
)
from services.llm.models import (
    LLMMessage,
    LLMParameters,
    LLMResponse,
    LLMStreamChunk,
)
from services.llm.provider import BaseLLMProvider

logger = logging.getLogger(__name__)

NOTICE_AR = "المساعد يعمل حالياً بنموذج محلي، وقد تكون الإجابات أبطأ من المعتاد."


def should_fall_back(exc: BaseException) -> bool:
    """True for a failure of the online provider that the local model can cover."""
    if isinstance(exc, BudgetExceededError):
        return exc.code == BudgetExceededError.BUDGET_EXCEEDED
    if isinstance(exc, (InvalidPromptError, ProviderRefusalError)):
        return False
    return isinstance(
        exc,
        (
            # 5xx, network, timeout, deadline, 429, 404, and a malformed or
            # empty response body
            LLMProviderError,
            OutboundBlockedError,
            LLMConfigurationError,  # auth (401/403), no price, ...
        ),
    )


def is_private_base(url: str | None) -> bool:
    """True when ``url``'s host is localhost or a loopback/private IP address.
    A hostname is not resolved: it could point anywhere. Link-local and
    unspecified addresses (0.0.0.0, ::) are not a known machine either."""
    host = (urlsplit(url or "").hostname or "").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.is_link_local or address.is_unspecified:
        return False
    return address.is_loopback or address.is_private


def _counts_against_primary(exc: BaseException) -> bool:
    return not isinstance(exc, OutboundBlockedError)


# --- telling the caller ------------------------------------------------------------


@dataclass
class Degraded:
    """Set while a request runs; ``used`` once the fallback answered a call."""

    used: bool = False


# Every tracker in effect: blocks nest (the route tracks the request, the RAG
# chain tracks one answer, to keep fallback answers out of the cache).
_degraded: ContextVar[tuple[Degraded, ...]] = ContextVar("llm_degraded", default=())


@contextmanager
def track_degraded() -> Iterator[Degraded]:
    """Model calls in the block mark the returned object (and every enclosing
    tracker's) when the fallback answers. It is one shared object, so calls in
    ``asyncio.to_thread`` or in tasks started inside the block mark it too."""
    state = Degraded()
    token = _degraded.set((*_degraded.get(), state))
    try:
        yield state
    finally:
        try:
            _degraded.reset(token)
        except ValueError:  # an async generator closed from another context
            pass


def _mark_degraded() -> None:
    for state in _degraded.get():
        state.used = True


def degraded_fields(used: bool) -> dict[str, Any]:
    """``degraded`` / ``notice_ar`` for a response."""
    return {"degraded": used, "notice_ar": NOTICE_AR if used else None}


def primary_skipped(provider: BaseLLMProvider) -> bool:
    """True when ``provider`` currently answers with its fallback (breaker
    open), known before any call is made."""
    return isinstance(provider, FallbackProvider) and provider.breaker.is_open()


# --- the breaker ---------------------------------------------------------------------

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"


class CircuitBreaker:
    """When to skip the primary. Thread-safe; ``clock`` is monotonic seconds."""

    def __init__(
        self,
        *,
        threshold: int = 3,
        window: float = 60.0,
        cooldown: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.threshold = max(1, threshold)
        self.window = window
        self.cooldown = cooldown
        self.clock = clock
        self.state = CLOSED
        self._failures: list[float] = []
        self._open_until = 0.0
        self._lock = threading.Lock()

    def _set(self, state: str, reason: str) -> None:
        if state != self.state:
            level = logging.INFO if state == HALF_OPEN else logging.WARNING
            logger.log(level, "LLM breaker %s -> %s (%s)", self.state, state, reason)
        self.state = state

    def is_open(self) -> bool:
        """True while calls skip the primary (open, before its cool-down ends)."""
        with self._lock:
            return self.state == OPEN and self.clock() < self._open_until

    def allow_primary(self) -> bool:
        """Try the primary for this call? After the cool-down, one call probes
        it (half-open); the others keep skipping it until the probe ends."""
        with self._lock:
            if self.state == CLOSED:
                return True
            if self.state == OPEN and self.clock() >= self._open_until:
                self._set(HALF_OPEN, "probing the primary")
                return True
            return False

    def success(self) -> None:
        with self._lock:
            self._failures.clear()
            self._set(CLOSED, "the primary answered")

    def failure(self, exc: BaseException) -> None:
        with self._lock:
            now = self.clock()
            budget = isinstance(exc, BudgetExceededError)
            self._failures = [t for t in self._failures if now - t < self.window]
            self._failures.append(now)
            if (
                budget
                or self.state == HALF_OPEN
                or len(self._failures) >= self.threshold
            ):
                self._open_until = now + self.cooldown
                self._set(OPEN, type(exc).__name__)

    def released(self) -> None:
        """A probe ended without saying anything about the primary's health (a
        bad request, or the call was cancelled): let the next call probe."""
        with self._lock:
            if self.state == HALF_OPEN:
                self.state = OPEN
                self._open_until = self.clock()


# --- the provider ---------------------------------------------------------------------


class FallbackProvider(BaseLLMProvider):
    """``primary``, or ``fallback`` when the primary can't answer (see module)."""

    def __init__(
        self,
        primary: BaseLLMProvider,
        fallback: BaseLLMProvider,
        breaker: CircuitBreaker,
    ) -> None:
        self.primary = primary
        self.fallback = fallback  # on our network: it gets unredacted text
        self.breaker = breaker

    def __getattr__(self, name: str) -> Any:  # api_base, timeout, ... of primary
        return getattr(self.primary, name)

    def __repr__(self) -> str:
        return f"FallbackProvider({self.primary!r}, {self.fallback!r})"

    @property
    def name(self) -> str:
        return self.primary.name

    @property
    def model_name(self) -> str:
        return self.primary.model_name

    def bind(self, **context: Any) -> FallbackProvider:
        """Both providers bound to the same user/purpose; same breaker."""
        from services.llm.usage import bind_usage

        return FallbackProvider(
            bind_usage(self.primary, **context),
            bind_usage(self.fallback, **context),
            self.breaker,
        )

    def _failed(self, exc: Exception) -> bool:
        """Note the primary's failure; True if the fallback should answer."""
        if not should_fall_back(exc):
            self.breaker.released()
            return False
        if isinstance(
            exc, (LLMConfigurationError, ModelNotFoundError)
        ) and not isinstance(exc, OutboundBlockedError):
            logger.error(
                "LLM primary %s misconfigured (%s): answering with the fallback",
                self.primary.name,
                type(exc).__name__,
            )
        if _counts_against_primary(exc):
            self.breaker.failure(exc)
        else:
            self.breaker.released()
        logger.warning(
            "LLM fallback: %s failed (%s), using %s",
            self.primary.name,
            type(exc).__name__,
            self.fallback.name,
        )
        return True

    def _stream_ended(self, exc: BaseException | None) -> None:
        """The primary's stream ended after its first chunk; the answer stays on
        the primary either way. A failure there counts against it like one
        before the first chunk, so a primary that keeps dropping answers still
        opens the breaker."""
        if exc is None or isinstance(exc, GeneratorExit):  # done, or the caller stopped
            self.breaker.success()
        elif (
            isinstance(exc, Exception)
            and should_fall_back(exc)
            and _counts_against_primary(exc)
        ):
            self.breaker.failure(exc)
        else:  # cancelled, or an error that says nothing about the primary
            self.breaker.released()

    def _fallback_failed(self, primary: Exception | None, exc: Exception) -> NoReturn:
        logger.error(
            "LLM fallback %s failed too (%s)", self.fallback.name, type(exc).__name__
        )
        user_limit = (
            isinstance(exc, BudgetExceededError)
            and exc.code == BudgetExceededError.USER_LIMIT_REACHED
        )
        if primary is not None and not user_limit:
            raise primary from exc
        raise exc

    def generate(
        self, messages: list[LLMMessage], parameters: LLMParameters | None = None
    ) -> LLMResponse:
        primary_exc: Exception | None = None
        if self.breaker.allow_primary():
            try:
                response = self.primary.generate(messages, parameters)
            except Exception as exc:
                if not self._failed(exc):
                    raise
                primary_exc = exc
            except BaseException:  # cancelled: a probe must not stay half-open
                self.breaker.released()
                raise
            else:
                self.breaker.success()
                return response
        try:
            response = self.fallback.generate(messages, parameters)
        except Exception as exc:
            self._fallback_failed(primary_exc, exc)
        _mark_degraded()
        return response

    async def agenerate(
        self, messages: list[LLMMessage], parameters: LLMParameters | None = None
    ) -> LLMResponse:
        primary_exc: Exception | None = None
        if self.breaker.allow_primary():
            try:
                response = await self.primary.agenerate(messages, parameters)
            except Exception as exc:
                if not self._failed(exc):
                    raise
                primary_exc = exc
            except BaseException:  # cancelled: a probe must not stay half-open
                self.breaker.released()
                raise
            else:
                self.breaker.success()
                return response
        try:
            response = await self.fallback.agenerate(messages, parameters)
        except Exception as exc:
            self._fallback_failed(primary_exc, exc)
        _mark_degraded()
        return response

    def stream(
        self, messages: list[LLMMessage], parameters: LLMParameters | None = None
    ) -> Iterator[LLMStreamChunk]:
        primary_exc: Exception | None = None
        if self.breaker.allow_primary():
            chunks = self.primary.stream(messages, parameters)
            try:
                first = next(chunks, None)
            except Exception as exc:
                chunks.close()
                if not self._failed(exc):
                    raise
                primary_exc = exc
            except BaseException:
                chunks.close()
                self.breaker.released()
                raise
            else:  # from here on, never switch models
                try:
                    if first is not None:
                        yield first
                    yield from chunks
                except BaseException as exc:
                    self._stream_ended(exc)
                    raise
                finally:
                    chunks.close()
                self._stream_ended(None)
                return
        chunks = self.fallback.stream(messages, parameters)
        try:
            try:
                first = next(chunks, None)
            except Exception as exc:
                self._fallback_failed(primary_exc, exc)
            _mark_degraded()
            if first is not None:
                yield first
            yield from chunks
        finally:
            chunks.close()

    async def astream(
        self, messages: list[LLMMessage], parameters: LLMParameters | None = None
    ) -> AsyncIterator[LLMStreamChunk]:
        primary_exc: Exception | None = None
        if self.breaker.allow_primary():
            async with aclosing(self.primary.astream(messages, parameters)) as chunks:
                try:
                    first = await anext(chunks, None)
                except Exception as exc:
                    if not self._failed(exc):
                        raise
                    primary_exc = exc
                except BaseException:  # cancelled before the first chunk
                    self.breaker.released()
                    raise
                else:  # from here on, never switch models
                    try:
                        if first is not None:
                            yield first
                        async for chunk in chunks:
                            yield chunk
                    except BaseException as exc:
                        self._stream_ended(exc)
                        raise
                    self._stream_ended(None)
                    return
        async with aclosing(self.fallback.astream(messages, parameters)) as chunks:
            try:
                first = await anext(chunks, None)
            except Exception as exc:
                self._fallback_failed(primary_exc, exc)
            _mark_degraded()
            if first is not None:
                yield first
            async for chunk in chunks:
                yield chunk

    async def health_check(self) -> bool:
        """The primary's health only: ``name`` and ``model_name`` are the
        primary's, so an up fallback must not hide its outage."""
        return await self.primary.health_check()


def primary_of(provider: BaseLLMProvider) -> BaseLLMProvider:
    """The configured provider without its fallback: what the admin
    diagnostics (``/llm/health``, ``/llm/trial``) check and trial."""
    return provider.primary if isinstance(provider, FallbackProvider) else provider


def warn_if_unreachable(provider: BaseLLMProvider) -> None:
    """At startup, in the background: log a warning (never fail) when the
    fallback can't be reached."""
    import asyncio

    def check() -> None:
        try:
            ok = asyncio.run(provider.health_check())
        except Exception:
            ok = False
        if not ok:
            logger.warning(
                "LLM fallback %s (%s) is not reachable: OpenAI failures will "
                "not be covered until it is",
                provider.name,
                provider.model_name,
            )

    threading.Thread(target=check, name="llm-fallback-check", daemon=True).start()
