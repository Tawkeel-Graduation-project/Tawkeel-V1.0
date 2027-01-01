"""LLM spending guard (SCRUM-484) without a database: metering, cost, budgets,
alerts, and how each call path binds its user and purpose.

The ledger here is in memory (tests/usage_fakes.py); the PostgreSQL ledger,
the rollback guarantee and the admin endpoints are tested in
test_llm_usage_integration.py.
"""

import asyncio
import json
import threading
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from services.intake import service as intake_svc
from services.intake.agent import new_intake_state
from services.llm.exceptions import (
    BudgetExceededError,
    InvalidPromptError,
    LLMConfigurationError,
    ModelNotFoundError,
    ProviderAuthError,
    ProviderRateLimitedError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from services.llm.models import LLMMessage, LLMResponse, LLMStreamChunk, TokenUsage
from services.llm.provider import BaseLLMProvider
from services.llm.providers.mock import MockLLMProvider
from services.llm.structured import generate_structured
from services.llm.usage import (
    CASE_SUMMARY,
    CHAT,
    INTAKE,
    OTHER,
    TRIAL,
    Meter,
    MeteredProvider,
    Price,
    UsageContext,
    bind_usage,
    cairo_day,
    cairo_month,
    configure_meter,
    cost_micros,
    estimate_tokens,
)
from sqlalchemy.orm import Session
from usage_fakes import InMemoryLedger

from app.auth.dependencies import get_current_user
from app.client.router import get_chat_provider, get_intake_provider
from app.credits.charging import QuestionCharge, get_question_charge
from app.db.models import Conversation, User
from app.db.session import get_db
from app.llm.router import get_provider
from app.main import app

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
USER = uuid.uuid4()
MSGS = [LLMMessage.system("أنت مساعد"), LLMMessage.user("سؤال عن قانون العمل")]
PRICE = Price(Decimal("1"), Decimal("2"))  # 1 / 2 micros per token


class Scripted(BaseLLMProvider):
    """A provider whose calls and answers the test controls."""

    def __init__(self, *, name="openai", model="gpt-x", answers=None, chunks=None):
        self._name, self._model = name, model
        self.answers = list(answers or [])
        self.chunks = chunks or []
        self.calls = 0

    @property
    def name(self):
        return self._name

    @property
    def model_name(self):
        return self._model

    def _next(self):
        self.calls += 1
        answer = self.answers.pop(0) if self.answers else "{}"
        if isinstance(answer, Exception):
            raise answer
        return answer

    def generate(self, messages, parameters=None):
        answer = self._next()
        if isinstance(answer, LLMResponse):
            return answer
        return LLMResponse(
            content=answer,
            model=self._model,
            provider=self._name,
            usage=TokenUsage(prompt_tokens=100, completion_tokens=10, total_tokens=110),
        )

    async def agenerate(self, messages, parameters=None):
        return self.generate(messages, parameters)

    def stream(self, messages, parameters=None):
        self.calls += 1
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    async def astream(self, messages, parameters=None):
        for chunk in self.stream(messages, parameters):
            yield chunk

    async def health_check(self):
        return True


def _chunks(n=3, usage=True):
    out = [LLMStreamChunk(delta=f"كلمة{i} ") for i in range(n)]
    final_usage = (
        TokenUsage(prompt_tokens=50, completion_tokens=n, total_tokens=50 + n)
        if usage
        else None
    )
    out.append(LLMStreamChunk(delta="", is_complete=True, usage=final_usage))
    return out


@pytest.fixture
def meter():
    posted: list[tuple[str, str]] = []
    m = Meter(
        InMemoryLedger(),
        prices={"gpt-x": PRICE},
        clock=lambda: NOW,
        post=lambda url, text: posted.append((url, text)),
        run_in_background=lambda job: job(),
    )
    m.posted = posted
    configure_meter(m)
    return m


def _metered(inner, purpose=CHAT, user=USER):
    return MeteredProvider(inner, UsageContext(user_id=user, purpose=purpose))


def _rows(meter):
    return meter.ledger.entries


# --- cost and estimates -----


def test_cost_is_micros_per_token_rounded_up() -> None:
    price = Price(Decimal("0.15"), Decimal("0.60"))
    assert cost_micros(price, 1000, 500) == 450  # 150 + 300
    assert cost_micros(price, 1, 0) == 1  # 0.15 rounds up
    assert cost_micros(price, 0, 0) == 0
    assert cost_micros(PRICE, 1_000_000, 1_000_000) == 3_000_000  # $3


def test_estimate_tokens() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcdefg") == 3


# --- Cairo periods (fake clock) -----


@pytest.mark.parametrize(
    ("now", "month", "month_start", "day", "day_start"),
    [
        # Winter, UTC+2: 22:30 UTC on Nov 30 is already Dec 1 in Cairo.
        (
            datetime(2026, 11, 30, 22, 30, tzinfo=UTC),
            "2026-12",
            datetime(2026, 11, 30, 22, 0),
            "2026-12-01",
            datetime(2026, 11, 30, 22, 0),
        ),
        (
            datetime(2026, 11, 30, 21, 59, tzinfo=UTC),
            "2026-11",
            datetime(2026, 10, 31, 22, 0),
            "2026-11-30",
            datetime(2026, 11, 29, 22, 0),
        ),
        # Summer time, UTC+3.
        (
            datetime(2026, 6, 30, 21, 30, tzinfo=UTC),
            "2026-07",
            datetime(2026, 6, 30, 21, 0),
            "2026-07-01",
            datetime(2026, 6, 30, 21, 0),
        ),
    ],
)
def test_cairo_month_and_day(now, month, month_start, day, day_start) -> None:
    m, d = cairo_month(now), cairo_day(now)
    assert (m.key, m.start) == (month, month_start)
    assert (d.key, d.start) == (day, day_start)
    assert d.end - d.start in (
        timedelta(hours=23),
        timedelta(hours=24),
        timedelta(hours=25),
    )


# --- one row per provider call -----


def test_generate_records_one_row_with_cost(meter) -> None:
    _metered(Scripted(answers=["ok"])).generate(MSGS)
    (row,) = _rows(meter)
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (
        100,
        10,
        110,
    )
    assert row.cost_usd_micros == 120  # 100*1 + 10*2
    assert (row.provider, row.model, row.outcome, row.estimated) == (
        "openai",
        "gpt-x",
        "ok",
        False,
    )
    assert row.context == UsageContext(user_id=USER, purpose=CHAT)
    assert row.created_at == NOW.replace(tzinfo=None)


@pytest.mark.anyio
async def test_agenerate_records_one_row(meter) -> None:
    await _metered(Scripted(answers=["ok"])).agenerate(MSGS)
    assert len(_rows(meter)) == 1


def test_complete_stream_records_reported_usage(meter) -> None:
    list(_metered(Scripted(chunks=_chunks(3))).stream(MSGS))
    (row,) = _rows(meter)
    assert (row.prompt_tokens, row.completion_tokens, row.outcome) == (50, 3, "ok")
    assert row.estimated is False


def test_cut_stream_records_an_estimate(meter) -> None:
    stream = _metered(Scripted(chunks=_chunks(5))).stream(MSGS)
    next(stream), next(stream)
    stream.close()  # the client went away
    (row,) = _rows(meter)
    prompt = sum(estimate_tokens(m.content) for m in MSGS)
    assert (row.prompt_tokens, row.completion_tokens) == (prompt, 2)
    assert (row.outcome, row.estimated) == ("cut", True)
    assert row.cost_usd_micros == prompt * 1 + 2 * 2


@pytest.mark.anyio
async def test_cut_async_stream_records_an_estimate(meter) -> None:
    stream = _metered(Scripted(chunks=_chunks(5))).astream(MSGS)
    await stream.__anext__()
    await stream.aclose()
    (row,) = _rows(meter)
    assert (row.completion_tokens, row.outcome, row.estimated) == (1, "cut", True)


def test_stream_failing_midway_records_an_estimate(meter) -> None:
    chunks = [LLMStreamChunk(delta="a"), ProviderUnavailableError("reset")]
    with pytest.raises(ProviderUnavailableError):
        list(_metered(Scripted(chunks=chunks)).stream(MSGS))
    (row,) = _rows(meter)
    assert (row.completion_tokens, row.outcome, row.estimated) == (1, "error", True)


def test_stream_without_reported_usage_is_estimated(meter) -> None:
    list(_metered(Scripted(chunks=_chunks(4, usage=False))).stream(MSGS))
    (row,) = _rows(meter)
    assert (row.completion_tokens, row.outcome, row.estimated) == (4, "ok", True)


def test_stream_counts_whitespace_chunks_for_billing_and_refusal(meter) -> None:
    """PR #560 #69: whitespace chunks count toward completion tokens, while
    whitespace-only pre-refusal is still recorded as a refusal failure."""
    from services.llm.exceptions import ProviderRefusalError

    # Non-refusal stream ending without usage counts newline/space deltas.
    ws_chunks = [
        LLMStreamChunk(delta="hello"),
        LLMStreamChunk(delta="\n"),
        LLMStreamChunk(delta="  "),
        LLMStreamChunk(delta="world"),
        LLMStreamChunk(delta="", is_complete=True),
    ]
    list(_metered(Scripted(chunks=ws_chunks)).stream(MSGS))
    (ok_row,) = _rows(meter)
    assert (ok_row.completion_tokens, ok_row.outcome, ok_row.estimated) == (
        4,
        "ok",
        True,
    )

    # Whitespace-only delta followed by non-billable refusal records refusal.
    refusal_chunks = [
        LLMStreamChunk(delta="  "),
        ProviderRefusalError("declined", billable=False),
    ]
    with pytest.raises(ProviderRefusalError):
        list(_metered(Scripted(chunks=refusal_chunks)).stream(MSGS))
    rows = _rows(meter)
    assert rows[-1].completion_tokens == 0
    assert rows[-1].outcome == "error"


def test_stream_billable_refusal_keeps_received_tokens_without_usage(meter) -> None:
    """Mid-stream billable refusal without final usage keeps streamed tokens."""
    from services.llm.exceptions import ProviderRefusalError

    chunks = [
        LLMStreamChunk(delta="a"),
        LLMStreamChunk(delta=" "),
        LLMStreamChunk(delta="b"),
        ProviderRefusalError("declined", billable=True),
    ]
    with pytest.raises(ProviderRefusalError):
        list(_metered(Scripted(chunks=chunks)).stream(MSGS))
    (row,) = _rows(meter)
    assert (row.completion_tokens, row.outcome, row.estimated) == (3, "error", True)


@pytest.mark.anyio
async def test_astream_counts_whitespace_chunks_for_billing_and_refusal(meter) -> None:
    from services.llm.exceptions import ProviderRefusalError

    ws_chunks = [
        LLMStreamChunk(delta="a"),
        LLMStreamChunk(delta="\n"),
        LLMStreamChunk(delta=" "),
        LLMStreamChunk(delta="", is_complete=True),
    ]
    _ = [c async for c in _metered(Scripted(chunks=ws_chunks)).astream(MSGS)]
    (ok_row,) = _rows(meter)
    assert (ok_row.completion_tokens, ok_row.outcome, ok_row.estimated) == (
        3,
        "ok",
        True,
    )

    refusal_chunks = [
        LLMStreamChunk(delta="\n  "),
        ProviderRefusalError("declined", billable=False),
    ]
    with pytest.raises(ProviderRefusalError):
        _ = [c async for c in _metered(Scripted(chunks=refusal_chunks)).astream(MSGS)]
    rows = _rows(meter)
    assert rows[-1].completion_tokens == 0
    assert rows[-1].outcome == "error"


@pytest.mark.anyio
async def test_astream_billable_refusal_keeps_received_tokens_without_usage(
    meter,
) -> None:
    """Async mid-stream billable refusal without final usage keeps streamed tokens."""
    from services.llm.exceptions import ProviderRefusalError

    chunks = [
        LLMStreamChunk(delta="a"),
        LLMStreamChunk(delta=" "),
        LLMStreamChunk(delta="b"),
        ProviderRefusalError("declined", billable=True),
    ]
    with pytest.raises(ProviderRefusalError):
        _ = [c async for c in _metered(Scripted(chunks=chunks)).astream(MSGS)]
    (row,) = _rows(meter)
    assert (row.completion_tokens, row.outcome, row.estimated) == (3, "error", True)


def test_stream_zero_width_only_before_nonbillable_refusal_is_zero(meter) -> None:
    from services.llm.exceptions import ProviderRefusalError

    for zw in ("\u200b\u200e", "\u2060", "\u202e", "\u2066"):
        chunks = [
            LLMStreamChunk(delta=zw),
            ProviderRefusalError("declined", billable=False),
        ]
        with pytest.raises(ProviderRefusalError):
            list(_metered(Scripted(chunks=chunks)).stream(MSGS))
        row = _rows(meter)[-1]
        assert (row.prompt_tokens, row.completion_tokens, row.outcome) == (
            0,
            0,
            "error",
        ), repr(zw)


def test_timeout_records_the_prompt_estimate_and_other_errors_zero(meter) -> None:
    provider = _metered(Scripted(answers=[ProviderTimeoutError("t"), ValueError("x")]))
    for _ in range(2):
        with pytest.raises(Exception):
            provider.generate(MSGS)
    timeout, other = _rows(meter)
    assert timeout.outcome == "error" and timeout.estimated is True
    assert timeout.prompt_tokens == sum(estimate_tokens(m.content) for m in MSGS)
    assert (other.total_tokens, other.estimated, other.outcome) == (0, False, "error")


@pytest.mark.anyio
async def test_policy_400_refusal_records_zero_and_http_200_refusal_bills(
    meter,
) -> None:
    """PR #560 Thread #47: HTTP 400 policy refusal (billable=False) charges 0 tokens
    across generate/agenerate/stream/astream; HTTP 200 refusals still bill."""
    from services.llm.exceptions import ProviderRefusalError
    from services.llm.models import TokenUsage

    # HTTP 400 policy refusal across sync/async generate and sync/async stream.
    def _refuse_400() -> ProviderRefusalError:
        return ProviderRefusalError("refused (invalid_prompt)", billable=False)

    with pytest.raises(ProviderRefusalError):
        _metered(Scripted(answers=[_refuse_400()])).generate(MSGS)
    with pytest.raises(ProviderRefusalError):
        await _metered(Scripted(answers=[_refuse_400()])).agenerate(MSGS)
    with pytest.raises(ProviderRefusalError):
        list(_metered(Scripted(chunks=[_refuse_400()])).stream(MSGS))
    with pytest.raises(ProviderRefusalError):
        async for _ in _metered(Scripted(chunks=[_refuse_400()])).astream(MSGS):
            pass

    for row in _rows(meter):
        assert (
            row.prompt_tokens,
            row.completion_tokens,
            row.total_tokens,
            row.cost_usd_micros,
            row.estimated,
            row.outcome,
        ) == (0, 0, 0, 0, False, "error")

    # HTTP 200 message.refusal without usage -> prompt estimate billed.
    with pytest.raises(ProviderRefusalError):
        _metered(
            Scripted(answers=[ProviderRefusalError("refused", usage=None)])
        ).generate(MSGS)
    est_row = _rows(meter)[-1]
    assert est_row.prompt_tokens == sum(estimate_tokens(m.content) for m in MSGS)
    assert est_row.completion_tokens == 0
    assert est_row.estimated is True
    assert est_row.outcome == "error"

    # HTTP 200 message.refusal with reported usage -> reported tokens billed.
    reported = TokenUsage(prompt_tokens=40, completion_tokens=5, total_tokens=45)
    with pytest.raises(ProviderRefusalError):
        _metered(
            Scripted(answers=[ProviderRefusalError("refused", usage=reported)])
        ).generate(MSGS)
    rep_row = _rows(meter)[-1]
    assert (rep_row.prompt_tokens, rep_row.completion_tokens, rep_row.total_tokens) == (
        40,
        5,
        45,
    )
    assert rep_row.estimated is False

    # Streaming >=1 chunk before billable=False refusal still bills prompt+completion.
    with pytest.raises(ProviderRefusalError):
        list(_metered(Scripted(chunks=[_chunks(1)[0], _refuse_400()])).stream(MSGS))
    mid_row = _rows(meter)[-1]
    assert mid_row.outcome == "error"
    assert mid_row.prompt_tokens == sum(estimate_tokens(m.content) for m in MSGS)
    assert mid_row.completion_tokens == 1
    assert mid_row.estimated is True

    # billable=False ignores attached usage consistently in generate() and stream().
    with pytest.raises(ProviderRefusalError):
        _metered(
            Scripted(
                answers=[
                    ProviderRefusalError("refused", billable=False, usage=reported)
                ]
            )
        ).generate(MSGS)
    with pytest.raises(ProviderRefusalError):
        list(
            _metered(
                Scripted(
                    chunks=[
                        ProviderRefusalError("refused", billable=False, usage=reported)
                    ]
                )
            ).stream(MSGS)
        )
    for row in _rows(meter)[-2:]:
        assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (
            0,
            0,
            0,
        )
    assert rep_row.outcome == "error"

    # PR #560 #61 sibling: streamed billable refusal (with or without leading
    # whitespace chunk) uses exact reported usage rather than chunk estimate.
    ws_chunk = LLMStreamChunk(delta=" ", is_complete=False)
    with pytest.raises(ProviderRefusalError):
        list(
            _metered(
                Scripted(
                    chunks=[
                        ws_chunk,
                        ProviderRefusalError("refused", usage=reported),
                    ]
                )
            ).stream(MSGS)
        )
    with pytest.raises(ProviderRefusalError):
        async for _ in _metered(
            Scripted(
                chunks=[
                    ws_chunk,
                    ProviderRefusalError("refused", usage=reported),
                ]
            )
        ).astream(MSGS):
            pass
    for row in _rows(meter)[-2:]:
        assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (
            40,
            5,
            45,
        )
        assert row.estimated is False
        assert row.outcome == "error"

    # Whitespace-only chunk before billable=False refusal charges 0 tokens.
    with pytest.raises(ProviderRefusalError):
        list(_metered(Scripted(chunks=[ws_chunk, _refuse_400()])).stream(MSGS))
    with pytest.raises(ProviderRefusalError):
        async for _ in _metered(Scripted(chunks=[ws_chunk, _refuse_400()])).astream(
            MSGS
        ):
            pass
    for row in _rows(meter)[-2:]:
        assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (
            0,
            0,
            0,
        )
        assert row.estimated is False
        assert row.outcome == "error"


class Answer(BaseModel):
    value: int


@pytest.mark.anyio
async def test_structured_repairs_and_retries_are_each_recorded(meter) -> None:
    inner = Scripted(
        answers=[ProviderUnavailableError("503"), "not json", '{"value": 1}']
    )
    result = await generate_structured(
        _metered(inner, purpose=INTAKE), MSGS, Answer, transient_backoff_seconds=0
    )
    assert result.value == Answer(value=1)
    assert inner.calls == 3
    assert [r.outcome for r in _rows(meter)] == ["error", "ok", "ok"]
    assert {r.context.purpose for r in _rows(meter)} == {INTAKE}


def test_local_and_mock_cost_nothing_but_are_recorded(meter) -> None:
    for name in ("mock", "ollama", "local"):
        _metered(Scripted(name=name, model="anything", answers=["ok"])).generate(MSGS)
    assert [r.cost_usd_micros for r in _rows(meter)] == [0, 0, 0]
    assert [r.total_tokens for r in _rows(meter)] == [110, 110, 110]


def test_missing_context_is_recorded_as_other_with_a_warning(meter, caplog) -> None:
    MeteredProvider(Scripted(answers=["ok"])).generate(MSGS)
    (row,) = _rows(meter)
    assert row.context == UsageContext(purpose=OTHER)
    assert "without a usage context" in caplog.text


def test_unknown_purpose_is_rejected() -> None:
    with pytest.raises(ValueError):
        UsageContext(purpose="marketing")


def test_bind_keeps_the_user_and_changes_the_purpose() -> None:
    provider = _metered(Scripted(), purpose=INTAKE)
    bound = bind_usage(provider, purpose=CASE_SUMMARY)
    assert bound.context == UsageContext(user_id=USER, purpose=CASE_SUMMARY)
    assert provider.context.purpose == INTAKE  # unchanged
    fake = Scripted()
    assert bind_usage(fake, purpose=CHAT) is fake  # unmetered fakes pass through


# --- prices -----


def test_online_model_without_price_is_never_called(meter) -> None:
    inner = Scripted(model="gpt-unpriced", answers=["ok"])
    with pytest.raises(LLMConfigurationError, match="No price"):
        _metered(inner).generate(MSGS)
    with pytest.raises(LLMConfigurationError):
        list(_metered(inner).stream(MSGS))
    assert inner.calls == 0 and _rows(meter) == []


def test_startup_requires_price_and_budget_for_online_models(meter) -> None:
    meter.require_configured("mock", "anything")
    with pytest.raises(LLMConfigurationError, match="LLM_MONTHLY_BUDGET_USD"):
        meter.require_configured("openai", "gpt-x")
    meter.monthly_budget_micros = 1
    meter.require_configured("openai", "gpt-x")
    with pytest.raises(LLMConfigurationError, match="LLM_PRICES"):
        meter.require_configured("openai", "gpt-other")


# --- budgets -----


def _spend(meter, micros, user=None, when=NOW, tokens=0):
    from services.llm.usage import UsageEntry

    meter.ledger.entries.append(
        UsageEntry(
            context=UsageContext(user_id=user, purpose=CHAT),
            provider="openai",
            model="gpt-x",
            prompt_tokens=tokens,
            completion_tokens=0,
            total_tokens=tokens,
            cost_usd_micros=micros,
            estimated=False,
            outcome="ok",
            created_at=when.astimezone(UTC).replace(tzinfo=None),
        )
    )


def test_cap_blocks_before_sending(meter) -> None:
    meter.monthly_budget_micros = 1000
    _spend(meter, 1000)
    inner = Scripted(answers=["ok"], chunks=_chunks())
    provider = _metered(inner)
    with pytest.raises(BudgetExceededError) as exc:
        provider.generate(MSGS)
    with pytest.raises(BudgetExceededError):
        list(provider.stream(MSGS))
    with pytest.raises(BudgetExceededError):
        asyncio.run(provider.agenerate(MSGS))
    assert inner.calls == 0
    assert len(_rows(meter)) == 1  # only the earlier spend
    err = exc.value
    assert (err.code, err.http_status, err.retryable) == ("budget_exceeded", 503, False)
    assert err.message_ar.startswith("المساعد الذكي متوقف مؤقتاً")
    # Until Cairo midnight on Jan 1 (22:00 UTC Dec 31).
    assert err.retry_after_seconds == int(
        (datetime(2026, 12, 31, 22, 0, tzinfo=UTC) - NOW).total_seconds()
    )


def test_just_under_the_cap_is_allowed(meter) -> None:
    meter.monthly_budget_micros = 1000
    _spend(meter, 999)
    _metered(Scripted(answers=["ok"])).generate(MSGS)


def test_last_months_spend_does_not_count(meter) -> None:
    meter.monthly_budget_micros = 1000
    # 23:59 Cairo on Nov 30 is November.
    _spend(meter, 5000, when=datetime(2026, 11, 30, 21, 59, tzinfo=UTC))
    _metered(Scripted(answers=["ok"])).generate(MSGS)


def test_user_daily_limit(meter) -> None:
    meter.user_daily_token_limit = 500
    other = uuid.uuid4()
    _spend(meter, 0, user=USER, tokens=500)
    _spend(meter, 0, user=other, tokens=10)
    # Yesterday (Cairo) doesn't count.
    _spend(
        meter,
        0,
        user=other,
        tokens=900,
        when=datetime(2026, 12, 14, 21, 59, tzinfo=UTC),
    )
    with pytest.raises(BudgetExceededError) as exc:
        _metered(Scripted(answers=["ok"])).generate(MSGS)
    assert (exc.value.code, exc.value.http_status) == ("user_limit_reached", 429)
    assert "اليومي" in exc.value.message_ar
    _metered(Scripted(answers=["ok"]), user=other).generate(MSGS)
    # No owner (startup, unbound): only the team cap applies.
    MeteredProvider(Scripted(answers=["ok"])).generate(MSGS)


def test_ledger_down_means_no_call(meter) -> None:
    meter.monthly_budget_micros = 1000
    meter.ledger.spent_micros = Mock(side_effect=RuntimeError("db down"))
    inner = Scripted(answers=["ok"])
    with pytest.raises(ProviderUnavailableError):
        _metered(inner).generate(MSGS)
    assert inner.calls == 0


def test_a_ledger_write_failure_keeps_the_answer(meter, caplog) -> None:
    meter.ledger.record = Mock(side_effect=RuntimeError("db down"))
    response = _metered(Scripted(answers=["ok"])).generate(MSGS)
    assert response.content == "ok"
    assert "NOT recorded" in caplog.text


# --- alerts -----


def test_alerts_fire_once_at_80_and_100_percent(meter) -> None:
    meter.monthly_budget_micros = 1000
    meter.webhook_url = "https://hooks.example/x"
    provider = _metered(Scripted(answers=["ok"] * 10))  # 120 micros per call
    for _ in range(6):  # 720
        provider.generate(MSGS)
    assert meter.ledger.alerts == {} and meter.posted == []
    provider.generate(MSGS)  # 840 -> 80%
    provider.generate(MSGS)  # 960, still one 80% alert
    assert list(meter.ledger.alerts) == [("2026-12", 80)]
    assert len(meter.posted) == 1 and "80%" in meter.posted[0][1]
    provider.generate(MSGS)  # 1080 -> 100%
    assert list(meter.ledger.alerts) == [("2026-12", 80), ("2026-12", 100)]
    assert len(meter.posted) == 2 and "100%" in meter.posted[1][1]
    with pytest.raises(BudgetExceededError):
        provider.generate(MSGS)
    assert len(meter.posted) == 2


def test_a_new_process_does_not_fire_twice(meter) -> None:
    """Another meter (another worker) over the same ledger sends nothing new."""
    meter.monthly_budget_micros = 1000
    _spend(meter, 700)
    _metered(Scripted(answers=["ok"])).generate(MSGS)  # 820: 80% fires here
    second = Meter(
        meter.ledger,
        prices=meter.prices,
        monthly_budget_micros=1000,
        clock=lambda: NOW,
        post=lambda *_: pytest.fail("posted twice"),
        run_in_background=lambda job: job(),
    )
    configure_meter(second)
    second.webhook_url = "https://hooks.example/x"
    _metered(Scripted(answers=["ok"])).generate(MSGS)  # 940: still 80%
    assert list(meter.ledger.alerts) == [("2026-12", 80)]


def test_two_concurrent_crossings_send_one_alert(meter) -> None:
    meter.monthly_budget_micros = 1000
    meter.webhook_url = "https://hooks.example/x"
    _spend(meter, 700)
    barrier = threading.Barrier(2)
    original = meter.ledger.spent_micros

    def spent_after_both_recorded(start, end):
        barrier.wait(timeout=5)  # both calls recorded before either checks
        return original(start, end)

    meter.ledger.spent_micros = spent_after_both_recorded
    meter.check = lambda _ctx, **_: None  # the race is in the alert, not the check
    threads = [
        threading.Thread(
            target=_metered(Scripted(answers=["ok"])).generate, args=(MSGS,)
        )
        for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert len(meter.ledger.alerts) == 1
    assert len(meter.posted) == 1


def test_a_failing_webhook_never_breaks_the_call(meter, caplog) -> None:
    meter.monthly_budget_micros = 100
    meter.webhook_url = "https://hooks.example/x"
    meter._post = Mock(side_effect=OSError("connection refused"))
    response = _metered(Scripted(answers=["ok"])).generate(MSGS)
    assert response.content == "ok"
    assert meter._post.call_count == 2  # 80% and 100% in one call
    assert "webhook failed" in caplog.text


def test_alerts_log_a_warning_without_a_webhook(meter, caplog) -> None:
    meter.monthly_budget_micros = 100
    _metered(Scripted(answers=["ok"])).generate(MSGS)
    assert "100% of the 2026-12 budget used" in caplog.text
    assert meter.posted == []


# --- call paths: who and why -----


def _user(role):
    return User(
        id=uuid.uuid4(),
        email=f"{role}@example.com",
        role=role,
        password_hash="x",
        created_at=datetime(2026, 12, 1),
    )


@pytest.fixture
def api(meter):
    db = Mock(spec=Session)
    acting = {"user": _user("client")}
    inner = MockLLMProvider(default_response="garbage")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    for dep in (get_chat_provider, get_intake_provider, get_provider):
        app.dependency_overrides[dep] = lambda: MeteredProvider(inner)
    # Unlimited: these tests use a mock database (credits: SCRUM-542 tests).
    app.dependency_overrides[get_question_charge] = lambda: QuestionCharge(
        None, None, "k"
    )
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            configure_meter(meter)  # startup installed the conftest meter
            yield SimpleNamespace(client=client, db=db, acting=acting, inner=inner)
    finally:
        app.dependency_overrides.clear()


def test_dependencies_return_metered_providers() -> None:
    from app.core.config import get_settings

    settings = get_settings()
    for dep in (get_chat_provider, get_intake_provider, get_provider):
        assert isinstance(dep(settings), MeteredProvider)


def _qa(db, user):
    db.get.return_value = None
    db.scalar.return_value = Conversation(id=uuid.uuid4(), user_id=user.id, type="qa")


@pytest.mark.parametrize("path", ["/client/chat", "/client/chat/stream"])
def test_chat_binds_the_client_and_chat(api, path) -> None:
    seen = {}

    async def fake_ask(db, **kw):
        seen["provider"] = kw["provider"]
        return uuid.uuid4(), SimpleNamespace()

    async def fake_stream(db, **kw):
        seen["provider"] = kw["provider"]
        yield {"type": "started"}

    target = "ask_stream" if path.endswith("stream") else "ask"
    with patch(
        f"app.client.router.{target}", fake_stream if "stream" in target else fake_ask
    ):
        api.client.post(path, json={"question": "سؤال قانوني عن العمل"})
    assert seen["provider"].context == UsageContext(
        user_id=api.acting["user"].id, purpose=CHAT
    )


def test_intake_turn_binds_the_client_and_intake(api) -> None:
    seen = {}

    async def fake_turn(db, provider, *a, **kw):
        seen["provider"] = provider
        raise intake_svc.IntakeTurnError("stop here")

    wf = SimpleNamespace(id=uuid.uuid4(), state={}, conversation_id=uuid.uuid4())
    with (
        patch("app.client.router._owned_intake", return_value=wf),
        patch("app.client.router.close_if_abandoned", return_value=wf),
        patch("app.client.router.take_turn", fake_turn),
    ):
        api.client.post(f"/client/intakes/{wf.id}/turns", json={"content": "نعم"})
    assert seen["provider"].context == UsageContext(
        user_id=api.acting["user"].id, purpose=INTAKE
    )


@pytest.mark.anyio
async def test_case_summary_is_recorded_as_case_summary(meter) -> None:
    """take_turn passes the summary pass its own purpose, same user."""
    run = SimpleNamespace(
        id=uuid.uuid4(),
        state={"phase": "INTAKE", "intake": new_intake_state(), "context": {}},
    )
    run.state["intake"]["turns"] = [{"role": "agent", "content": "؟", "field": None}]
    outcome = SimpleNamespace(
        complete=True,
        model_ok=True,
        model_skipped=False,
        state=new_intake_state(),
        source="model",
        target_field=None,
        changed_fields=[],
        overrides=[],
        exit_reason="client_finished",
    )
    seen = {}

    async def summary(provider, state, context):
        seen["provider"] = provider
        return state

    provider = _metered(Scripted(), purpose=INTAKE)
    with (
        patch.object(intake_svc, "get_run", return_value=run),
        patch.object(intake_svc, "run_turn", AsyncMock(return_value=outcome)),
        patch.object(intake_svc, "generate_case_summary", summary),
        patch.object(intake_svc, "with_validation", lambda state, _ctx: state),
        patch.object(intake_svc, "log_event"),
        patch.object(intake_svc, "apply_transition"),
        patch.object(intake_svc, "_ensure_open"),
        patch.object(
            intake_svc, "intake_state", side_effect=lambda r: r.state["intake"]
        ),
    ):
        await intake_svc.take_turn(
            Mock(spec=Session), provider, run.id, actor_id=USER, client_message="لا"
        )
    assert seen["provider"].context == UsageContext(user_id=USER, purpose=CASE_SUMMARY)


def test_trial_binds_the_admin_and_trial(api, meter) -> None:
    api.acting["user"] = _user("admin")
    resp = api.client.post("/llm/trial", json={"prompt": "سؤال"})
    assert resp.status_code == 200, resp.text
    (row,) = _rows(meter)
    assert row.context == UsageContext(user_id=api.acting["user"].id, purpose=TRIAL)
    assert row.provider == "mock" and row.cost_usd_micros == 0


def test_trial_stream_records_one_row(api, meter) -> None:
    api.acting["user"] = _user("admin")
    api.client.post("/llm/trial", json={"prompt": "سؤال", "streaming": True})
    assert len(_rows(meter)) == 1


# --- friendly messages -----


@pytest.fixture
def over_budget(meter):
    meter.monthly_budget_micros = 1000
    _spend(meter, 1000)
    return meter


def _budget_detail(resp):
    detail = resp.json()["detail"]
    assert detail["code"] == "budget_exceeded"
    assert detail["message_ar"] == BudgetExceededError.MESSAGES_AR["budget_exceeded"]
    assert detail["retryable"] is False
    return detail


def test_chat_over_budget_is_503_and_nothing_is_saved(api, over_budget) -> None:
    _qa(api.db, api.acting["user"])
    with patch("app.client.router.ask", side_effect=AssertionError("called")):
        resp = api.client.post("/client/chat", json={"question": "سؤال قانوني"})
    assert resp.status_code == 503
    _budget_detail(resp)
    assert int(resp.headers["Retry-After"]) > 0
    api.db.commit.assert_not_called()


def test_chat_over_user_limit_is_429(api, meter) -> None:
    meter.user_daily_token_limit = 10
    _spend(meter, 0, user=api.acting["user"].id, tokens=10)
    _qa(api.db, api.acting["user"])
    resp = api.client.post("/client/chat", json={"question": "سؤال قانوني"})
    assert resp.status_code == 429
    assert resp.json()["detail"]["code"] == "user_limit_reached"


def test_chat_stream_over_budget_is_one_error_event(api, over_budget) -> None:
    _qa(api.db, api.acting["user"])
    with patch("app.client.router.ask_stream", side_effect=AssertionError("called")):
        resp = api.client.post("/client/chat/stream", json={"question": "سؤال قانوني"})
    assert resp.status_code == 200
    (line,) = resp.text.strip().splitlines()
    event = json.loads(line)
    assert event == {
        "type": "error",
        "error": {
            "code": "budget_exceeded",
            "message_ar": BudgetExceededError.MESSAGES_AR["budget_exceeded"],
            "retryable": False,
        },
    }


@pytest.mark.anyio
async def test_stream_cap_reached_midway_ends_with_the_error_event(meter) -> None:
    """The backstop: a call refused inside the answer becomes the error event."""
    from services.rag.chat import stream_error_event

    meter.monthly_budget_micros = 1000
    _spend(meter, 1000)
    with pytest.raises(BudgetExceededError) as exc:
        async for _ in _metered(Scripted(chunks=_chunks())).astream(MSGS):
            pass
    assert stream_error_event(exc.value)["error"]["code"] == "budget_exceeded"


def test_intake_over_budget_is_503_and_the_turn_never_starts(api, over_budget) -> None:
    wf = SimpleNamespace(id=uuid.uuid4(), state={}, conversation_id=uuid.uuid4())
    with (
        patch("app.client.router._owned_intake", return_value=wf),
        patch("app.client.router.close_if_abandoned", return_value=wf),
        patch("app.client.router.take_turn", side_effect=AssertionError("called")),
    ):
        resp = api.client.post(f"/client/intakes/{wf.id}/turns", json={"content": "x"})
    assert resp.status_code == 503
    _budget_detail(resp)


@pytest.mark.anyio
async def test_intake_cap_reached_midway_leaves_the_state_alone(meter) -> None:
    """The backstop: refused inside the turn, nothing is saved."""
    meter.monthly_budget_micros = 1000
    _spend(meter, 1000)
    intake = new_intake_state()
    intake["turns"] = [{"role": "agent", "content": "؟", "field": "facts"}]
    run = SimpleNamespace(id=uuid.uuid4(), state={"phase": "INTAKE", "intake": intake})
    db = Mock(spec=Session)
    with (
        patch.object(intake_svc, "get_run", return_value=run),
        patch.object(intake_svc, "_ensure_open"),
        pytest.raises(BudgetExceededError),
    ):
        await intake_svc.take_turn(
            db,
            _metered(Scripted(), purpose=INTAKE),
            run.id,
            actor_id=USER,
            client_message="x",
        )
    db.commit.assert_not_called()
    assert run.state["intake"] is intake


def test_trial_over_budget_is_503(api, over_budget) -> None:
    api.acting["user"] = _user("admin")
    resp = api.client.post("/llm/trial", json={"prompt": "سؤال"})
    assert resp.status_code == 503
    _budget_detail(resp)
    assert api.inner.recorded_parameters == []


# --- admin endpoints: roles and validation -----


@pytest.mark.parametrize(
    "path", ["/admin/usage/status", "/admin/usage/daily?from=2026-12-01&to=2026-12-02"]
)
@pytest.mark.parametrize("role", ["client", "lawyer"])
def test_usage_endpoints_are_admin_only(api, path, role) -> None:
    api.acting["user"] = _user(role)
    assert api.client.get(path).status_code == 403


@pytest.mark.parametrize(
    "query",
    [
        "from=2026-12-02&to=2026-12-01",
        "from=2026-01-01&to=2026-04-03",  # 93 days
        "from=2026-12-01",
        "from=2026-13-01&to=2026-12-01",
    ],
)
def test_daily_range_is_validated(api, query) -> None:
    api.acting["user"] = _user("admin")
    assert api.client.get(f"/admin/usage/daily?{query}").status_code == 422


@pytest.mark.parametrize(
    "exc",
    [
        ProviderAuthError("HTTP 401"),
        ModelNotFoundError("HTTP 404"),
        InvalidPromptError("HTTP 400"),
        ProviderRateLimitedError("HTTP 429"),
        ProviderUnavailableError("HTTP 503"),  # failed before any output
    ],
    ids=lambda e: type(e).__name__,
)
@pytest.mark.parametrize("call", ["generate", "stream"])
def test_a_refused_call_costs_nothing(meter, exc, call) -> None:
    """OpenAI doesn't bill a rejected request: no estimate (SCRUM-487 fix)."""
    provider = _metered(Scripted(answers=[exc], chunks=[exc]))
    with pytest.raises(type(exc)):
        if call == "generate":
            provider.generate(MSGS)
        else:
            list(provider.stream(MSGS))
    (row,) = _rows(meter)
    assert (row.total_tokens, row.cost_usd_micros, row.estimated, row.outcome) == (
        0,
        0,
        False,
        "error",
    )


def test_a_timed_out_stream_is_still_estimated(meter) -> None:
    with pytest.raises(ProviderTimeoutError):
        list(_metered(Scripted(chunks=[ProviderTimeoutError("t")])).stream(MSGS))
    (row,) = _rows(meter)
    assert row.estimated and row.cost_usd_micros > 0
