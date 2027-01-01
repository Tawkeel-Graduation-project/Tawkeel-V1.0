"""LLM spending guard (SCRUM-484): usage ledger, budgets and alerts.

Every provider call made through ``get_llm_provider`` goes through
``MeteredProvider``, the one place that checks the budget and records usage
(like the outbound filter, SCRUM-526):

1. Before sending: the team's monthly spend must be under
   ``LLM_MONTHLY_BUDGET_USD`` and the user's (or guest's) tokens today under
   ``LLM_USER_DAILY_TOKEN_LIMIT``; otherwise ``BudgetExceededError`` and
   nothing is sent. An online model without a price is refused.
2. After the call: one ledger row per call, retries and repairs included (each
   is its own call), written by the ledger in its own transaction so it stays
   even if the request's transaction rolls back. A stream that stops before
   the provider reports usage is recorded as an estimate (``estimated``);
   a refused request (HTTP 4xx) or one that failed before any output costs 0.
3. When a recorded call takes the month past 80% or 100% of the budget, one
   alert per threshold per month (``Meter._alerts``): a WARNING log and the
   optional webhook. Deliberately no audit event: clients read events they
   are the actor of (GET /audit), and team spend is not theirs to see.

Who and what a call is for comes from the caller: ``bind_usage(provider,
user_id=..., purpose=...)``. A call without that context is recorded as
``other`` with a warning.

The check is approximate under concurrency: calls already in flight when the
cap is reached still finish and are recorded, so the month can overshoot by
those calls.

Months and days are calendar periods in Africa/Cairo. Costs are integer USD
micros (1 USD = 1_000_000); a price "per 1M tokens" is therefore micros per
token.
"""

from __future__ import annotations

import logging
import math
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from services.llm.exceptions import (
    BudgetExceededError,
    InvalidPromptError,
    LLMConfigurationError,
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
from services.llm.providers.local import _ZERO_WIDTH_RE

logger = logging.getLogger(__name__)

CHAT = "chat"
INTAKE = "intake"
CASE_SUMMARY = "case_summary"
TRIAL = "trial"
EVAL = "eval"  # offline evaluation runs (scripts/eval_*.py, SCRUM-429)
OTHER = "other"
PURPOSES = (CHAT, INTAKE, CASE_SUMMARY, TRIAL, EVAL, OTHER)

CAIRO = ZoneInfo("Africa/Cairo")
ALERT_THRESHOLDS = (80, 100)
# Providers that run on our own machines: recorded, but free.
FREE_PROVIDERS = frozenset({"mock", "local", "ollama"})
WEBHOOK_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class UsageContext:
    """Who a call is for and why. Set by the caller (``bind_usage``)."""

    user_id: uuid.UUID | None = None
    guest_session_id: str | None = None
    purpose: str = OTHER

    def __post_init__(self) -> None:
        if self.purpose not in PURPOSES:
            raise ValueError(f"Unknown LLM usage purpose: {self.purpose!r}")


@dataclass(frozen=True)
class Price:
    """USD per one million tokens (= USD micros per token)."""

    input_per_1m_usd: Decimal
    output_per_1m_usd: Decimal


FREE = Price(Decimal(0), Decimal(0))


@dataclass(frozen=True)
class UsageEntry:
    context: UsageContext
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd_micros: int
    estimated: bool
    outcome: str  # ok | error | cut
    created_at: datetime  # naive UTC


def cost_micros(price: Price, prompt_tokens: int, completion_tokens: int) -> int:
    """Cost in USD micros, rounded up (never under-count spend)."""
    exact = prompt_tokens * price.input_per_1m_usd + (
        completion_tokens * price.output_per_1m_usd
    )
    return math.ceil(exact)


def estimate_tokens(text: str) -> int:
    """Rough token count when the provider reported none.

    shortcut: ~3 characters per token (Arabic runs higher than English's ~4,
    so this errs on counting more); a real tokenizer if estimates matter.
    """
    return math.ceil(len(text) / 3) if text else 0


def _prompt_estimate(messages: list[LLMMessage]) -> int:
    return sum(estimate_tokens(m.content) for m in messages)


# HTTP 4xx (401/403, 404, 400/422, 429): the provider refused the request, so
# nothing was billed.
_REJECTED = (
    ProviderAuthError,
    ModelNotFoundError,
    InvalidPromptError,
    ProviderRateLimitedError,
)


def _billed_estimate(exc: BaseException | None, received: int) -> bool:
    """Whether a stream that ended this way may still have been billed: a
    finished, cut or timed-out stream, or one that failed after it started
    answering. Not a refused request (4xx) or one that failed before any
    output (5xx, network)."""
    if exc is None or isinstance(exc, ProviderTimeoutError):
        return True
    if isinstance(exc, _REJECTED):
        return False
    return received > 0


def micros_to_usd(micros: int) -> str:
    """Decimal string with 6 places, how the API shows money: "12.345678"."""
    return f"{Decimal(micros) / Decimal(1_000_000):.6f}"


class UsageLedger(Protocol):
    """Where usage rows and alerts live (``services.llm.ledger.SqlLedger``)."""

    def spent_micros(self, start: datetime, end: datetime) -> int: ...

    def tokens_used(
        self, context: UsageContext, start: datetime, end: datetime
    ) -> int: ...

    def record(self, entry: UsageEntry) -> None: ...

    def claim_alert(
        self,
        month: str,
        threshold: int,
        spend_micros: int,
        budget_micros: int,
    ) -> bool:
        """Create the (month, threshold) alert; False if it already exists."""
        ...


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None)


@dataclass(frozen=True)
class Period:
    key: str  # "2026-12" or "2026-12-06"
    start: datetime  # naive UTC, inclusive
    end: datetime  # naive UTC, exclusive


def cairo_month(now: datetime) -> Period:
    local = now.astimezone(CAIRO)
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = (start + timedelta(days=32)).replace(day=1)
    return Period(
        f"{start:%Y-%m}",
        _naive_utc(start),
        _naive_utc(nxt.replace(tzinfo=CAIRO)),
    )


def cairo_day(now: datetime) -> Period:
    local = now.astimezone(CAIRO)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    nxt = (start.replace(tzinfo=None) + timedelta(days=1)).replace(tzinfo=CAIRO)
    return Period(f"{start:%Y-%m-%d}", _naive_utc(start), _naive_utc(nxt))


def _post_webhook(url: str, text: str) -> None:
    import json
    import urllib.request

    body = json.dumps({"text": text, "content": text}).encode()  # Slack, Discord
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=WEBHOOK_TIMEOUT_SECONDS) as resp:
        resp.read()


def _in_background(job: Callable[[], None]) -> None:
    threading.Thread(target=job, name="llm-budget-alert", daemon=True).start()


class Meter:
    """Budget checks, usage recording and alerts over a ``UsageLedger``."""

    def __init__(
        self,
        ledger: UsageLedger,
        *,
        prices: Mapping[str, Price] | None = None,
        monthly_budget_micros: int = 0,
        user_daily_token_limit: int = 0,
        webhook_url: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        post: Callable[[str, str], None] = _post_webhook,
        run_in_background: Callable[[Callable[[], None]], None] = _in_background,
        free_fallback: bool = False,
    ) -> None:
        self.ledger = ledger
        self.prices = dict(prices or {})
        self.monthly_budget_micros = monthly_budget_micros
        self.user_daily_token_limit = user_daily_token_limit
        self.webhook_url = webhook_url
        self.clock = clock
        # A free local model answers when the online one can't (SCRUM-487):
        # the month's cap then doesn't refuse a request up front.
        self.free_fallback = free_fallback
        self._post = post
        self._run_in_background = run_in_background
        # (month, threshold) known to have fired, so most calls skip the claim.
        self._fired: set[tuple[str, int]] = set()

    # --- prices ---------------------------------------------------------------

    def price_for(self, provider: str, model: str) -> Price:
        if provider in FREE_PROVIDERS:
            return FREE
        price = self.prices.get(model)
        if price is None:
            raise LLMConfigurationError(
                f"No price for model {model!r} in LLM_PRICES; the monthly cap "
                "could not be enforced"
            )
        return price

    def require_configured(self, provider: str, model: str) -> None:
        """At startup: an online model needs a price and a monthly budget."""
        self.price_for(provider, model)
        if provider not in FREE_PROVIDERS and self.monthly_budget_micros <= 0:
            raise LLMConfigurationError(
                f"LLM_MONTHLY_BUDGET_USD must be set (> 0) for provider {provider!r}"
            )

    # --- before a call -----------------------------------------------------------

    def check(self, context: UsageContext, *, monthly: bool = True) -> None:
        """BudgetExceededError if the month's cap or the user's day is used up.
        ``monthly=False``: only the user's day (a free model spends nothing)."""
        now = self.clock()
        try:
            if monthly and self.monthly_budget_micros > 0:
                month = cairo_month(now)
                spent = self.ledger.spent_micros(month.start, month.end)
                if spent >= self.monthly_budget_micros:
                    raise BudgetExceededError(
                        BudgetExceededError.BUDGET_EXCEEDED,
                        retry_after_seconds=_seconds_until(now, month.end),
                    )
            has_owner = context.user_id is not None or context.guest_session_id
            if self.user_daily_token_limit > 0 and has_owner:
                day = cairo_day(now)
                used = self.ledger.tokens_used(context, day.start, day.end)
                if used >= self.user_daily_token_limit:
                    raise BudgetExceededError(
                        BudgetExceededError.USER_LIMIT_REACHED,
                        retry_after_seconds=_seconds_until(now, day.end),
                    )
        except BudgetExceededError:
            raise
        except Exception as exc:  # can't check: don't spend blind
            logger.error("LLM budget check failed: %s", type(exc).__name__)
            raise ProviderUnavailableError("LLM usage ledger unavailable") from exc

    # --- after a call --------------------------------------------------------------

    def record(
        self,
        context: UsageContext,
        provider: str,
        model: str,
        usage: TokenUsage | None,
        *,
        estimated_prompt: int,
        estimated_completion: int,
        outcome: str = "ok",
    ) -> UsageEntry:
        """Record one call; usage missing or all zero -> the estimate."""
        reported = usage is not None and (
            usage.total_tokens or usage.prompt_tokens or usage.completion_tokens
        )
        if reported:
            prompt, completion = usage.prompt_tokens, usage.completion_tokens
            total = usage.total_tokens or prompt + completion
        else:
            prompt, completion = estimated_prompt, estimated_completion
            total = prompt + completion
        try:
            price = self.price_for(provider, model)
        except LLMConfigurationError:
            price = FREE  # checked before sending; never lose the row
        entry = UsageEntry(
            context=context,
            provider=provider,
            model=model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            cost_usd_micros=cost_micros(price, prompt, completion),
            estimated=not reported and total > 0,
            outcome=outcome,
            created_at=_naive_utc(self.clock()),
        )
        try:
            self.ledger.record(entry)
        except Exception:
            # The user's answer is not thrown away for a ledger failure; the
            # log keeps the numbers.
            logger.exception(
                "LLM usage NOT recorded: provider=%s model=%s purpose=%s "
                "tokens=%d cost_micros=%d",
                provider,
                model,
                context.purpose,
                total,
                entry.cost_usd_micros,
            )
            return entry
        if entry.cost_usd_micros > 0:
            self._alerts()
        return entry

    def _alerts(self) -> None:
        budget = self.monthly_budget_micros
        if budget <= 0:
            return
        month = cairo_month(self.clock())
        pending = [t for t in ALERT_THRESHOLDS if (month.key, t) not in self._fired]
        if not pending:
            return
        try:
            spent = self.ledger.spent_micros(month.start, month.end)
            for threshold in pending:
                if spent * 100 < threshold * budget:
                    continue
                # The unique (month, threshold) row decides who fires, so two
                # concurrent crossings send one alert.
                claimed = self.ledger.claim_alert(month.key, threshold, spent, budget)
                self._fired.add((month.key, threshold))
                if claimed:
                    self._notify(month.key, threshold, spent, budget)
        except Exception:
            logger.exception("LLM budget alert check failed")

    def _notify(self, month: str, threshold: int, spent: int, budget: int) -> None:
        text = (
            f"Tawkeel LLM budget: {threshold}% of the {month} budget used "
            f"(${micros_to_usd(spent)} of ${micros_to_usd(budget)})."
        )
        if threshold >= 100:
            text += (
                " New AI calls are blocked until the budget is raised or the"
                " month ends."
            )
        logger.warning("%s", text)
        url = self.webhook_url
        if not url:
            return

        def send() -> None:
            try:
                self._post(url, text)
            except Exception as exc:  # never break anything for an alert
                logger.error("Budget alert webhook failed: %s", type(exc).__name__)

        try:
            self._run_in_background(send)
        except Exception:
            logger.exception("Budget alert webhook could not be started")


def _seconds_until(now: datetime, end_naive_utc: datetime) -> int:
    return max(1, math.ceil((end_naive_utc - _naive_utc(now)).total_seconds()))


# --- the process-wide meter ------------------------------------------------------

_meter: Meter | None = None


def configure_meter(meter: Meter | None) -> None:
    """Install the meter (app startup; tests). None removes it."""
    global _meter
    _meter = meter


def get_meter() -> Meter:
    if _meter is None:
        raise LLMConfigurationError("LLM usage metering is not configured")
    return _meter


def check_budget(
    *,
    user_id: uuid.UUID | None = None,
    guest_session_id: str | None = None,
    purpose: str = OTHER,
) -> None:
    """Pre-flight check for routes: fail before changing anything. With a
    free fallback (SCRUM-487) only the user's daily limit refuses here."""
    meter = get_meter()
    meter.check(
        UsageContext(
            user_id=user_id, guest_session_id=guest_session_id, purpose=purpose
        ),
        monthly=not meter.free_fallback,
    )


# --- the metered provider -----------------------------------------------------------


class MeteredProvider(BaseLLMProvider):
    """Wraps a provider: budget check before, one ledger row after, per call."""

    def __init__(
        self, inner: BaseLLMProvider, context: UsageContext | None = None
    ) -> None:
        self.inner = inner
        self.context = context

    def __getattr__(self, name: str) -> Any:  # api_base, timeout, ... of inner
        return getattr(self.inner, name)

    def __repr__(self) -> str:
        return f"MeteredProvider({self.inner!r}, {self.context!r})"

    @property
    def name(self) -> str:
        return self.inner.name

    @property
    def model_name(self) -> str:
        return self.inner.model_name

    def bind(self, **changes: Any) -> MeteredProvider:
        """A copy whose calls are for ``user_id`` / ``guest_session_id`` /
        ``purpose`` (unchanged fields are kept)."""
        return MeteredProvider(
            self.inner, replace(self.context or UsageContext(), **changes)
        )

    def _start(self) -> tuple[Meter, UsageContext]:
        context = self.context
        if context is None:
            logger.warning(
                "LLM call without a usage context (no user/purpose); "
                "recorded as 'other'"
            )
            context = UsageContext()
        meter = get_meter()
        # A free model spends nothing: only the user's day applies (SCRUM-487).
        meter.check(context, monthly=self.name not in FREE_PROVIDERS)
        meter.price_for(self.name, self.model_name)  # no price: never send
        return meter, context

    def _record(
        self,
        meter: Meter,
        context: UsageContext,
        messages: list[LLMMessage],
        usage: TokenUsage | None,
        *,
        completion_estimate: int,
        outcome: str,
        billed: bool = True,
    ) -> None:
        meter.record(
            context,
            self.name,
            self.model_name,
            usage,
            estimated_prompt=_prompt_estimate(messages) if billed else 0,
            estimated_completion=completion_estimate if billed else 0,
            outcome=outcome,
        )

    def _record_failure(
        self,
        meter: Meter,
        context: UsageContext,
        messages: list[LLMMessage],
        exc: Exception,
        *,
        estimated_completion: int = 0,
    ) -> None:
        # A timed-out or HTTP 200 refused request may still have been billed.
        # HTTP 400 policy rejections (billable=False) are rejected before generation.
        usage = (
            exc.usage
            if isinstance(exc, ProviderRefusalError) and exc.billable
            else None
        )
        bill_prompt = isinstance(exc, ProviderTimeoutError) or (
            isinstance(exc, ProviderRefusalError) and exc.billable
        )
        meter.record(
            context,
            self.name,
            self.model_name,
            usage,
            estimated_prompt=_prompt_estimate(messages) if bill_prompt else 0,
            estimated_completion=estimated_completion if bill_prompt else 0,
            outcome="error",
        )

    def generate(
        self, messages: list[LLMMessage], parameters: LLMParameters | None = None
    ) -> LLMResponse:
        meter, context = self._start()
        try:
            response = self.inner.generate(messages, parameters)
        except Exception as exc:
            self._record_failure(meter, context, messages, exc)
            raise
        self._record(
            meter,
            context,
            messages,
            response.usage,
            completion_estimate=estimate_tokens(response.content),
            outcome="ok",
        )
        return response

    async def agenerate(
        self, messages: list[LLMMessage], parameters: LLMParameters | None = None
    ) -> LLMResponse:
        meter, context = self._start()
        try:
            response = await self.inner.agenerate(messages, parameters)
        except Exception as exc:
            self._record_failure(meter, context, messages, exc)
            raise
        self._record(
            meter,
            context,
            messages,
            response.usage,
            completion_estimate=estimate_tokens(response.content),
            outcome="ok",
        )
        return response

    def stream(
        self, messages: list[LLMMessage], parameters: LLMParameters | None = None
    ) -> Iterator[LLMStreamChunk]:
        meter, context = self._start()
        chunks = self.inner.stream(messages, parameters)
        received, saw_content, final, failed, error = 0, False, None, False, None
        try:
            for chunk in chunks:
                if chunk.is_complete:
                    final = chunk
                elif chunk.delta:
                    received += 1
                    if _ZERO_WIDTH_RE.sub("", chunk.delta).strip():
                        saw_content = True
                yield chunk
        except Exception as exc:
            failed, error = True, exc
            raise
        finally:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()
            if (
                failed
                and final is None
                and isinstance(error, ProviderRefusalError)
                and (not saw_content or error.billable)
            ):
                self._record_failure(
                    meter,
                    context,
                    messages,
                    error,
                    estimated_completion=received,
                )
            else:
                self._record(
                    meter,
                    context,
                    messages,
                    final.usage if final else None,
                    completion_estimate=received,  # ~ one token per streamed chunk
                    outcome="ok" if final else ("error" if failed else "cut"),
                    billed=_billed_estimate(error, received),
                )

    async def astream(
        self, messages: list[LLMMessage], parameters: LLMParameters | None = None
    ) -> AsyncIterator[LLMStreamChunk]:
        meter, context = self._start()
        chunks = self.inner.astream(messages, parameters)
        received, saw_content, final, failed, error = 0, False, None, False, None
        try:
            async for chunk in chunks:
                if chunk.is_complete:
                    final = chunk
                elif chunk.delta:
                    received += 1
                    if _ZERO_WIDTH_RE.sub("", chunk.delta).strip():
                        saw_content = True
                yield chunk
        except Exception as exc:
            failed, error = True, exc
            raise
        finally:
            aclose = getattr(chunks, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:
                    logger.debug("Closing the inner stream failed", exc_info=True)
            if (
                failed
                and final is None
                and isinstance(error, ProviderRefusalError)
                and (not saw_content or error.billable)
            ):
                self._record_failure(
                    meter,
                    context,
                    messages,
                    error,
                    estimated_completion=received,
                )
            else:
                self._record(
                    meter,
                    context,
                    messages,
                    final.usage if final else None,
                    completion_estimate=received,
                    outcome="ok" if final else ("error" if failed else "cut"),
                    billed=_billed_estimate(error, received),
                )

    async def health_check(self) -> bool:
        return await self.inner.health_check()


def bind_usage(provider: BaseLLMProvider, **context: Any) -> BaseLLMProvider:
    """``provider`` bound to a user/guest and purpose. Providers that aren't
    metered (test fakes) are returned as they are."""
    from services.llm.fallback import FallbackProvider

    if isinstance(provider, (MeteredProvider, FallbackProvider)):
        return provider.bind(**context)
    return provider
