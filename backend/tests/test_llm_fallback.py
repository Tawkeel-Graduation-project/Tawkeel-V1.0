"""Falling back to the local model (SCRUM-487), without a network: fake
providers, the in-memory ledger and a fake clock."""

import asyncio
import http.client
import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from services.llm.exceptions import (
    BudgetExceededError,
    InvalidPromptError,
    LLMConfigurationError,
    LLMProviderError,
    ModelNotFoundError,
    OutboundBlockedError,
    OutputValidationError,
    ProviderAuthError,
    ProviderRateLimitedError,
    ProviderRefusalError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from services.llm.factory import get_llm_provider, reset_breaker
from services.llm.fallback import (
    CLOSED,
    HALF_OPEN,
    NOTICE_AR,
    OPEN,
    CircuitBreaker,
    FallbackProvider,
    is_private_base,
    primary_skipped,
    should_fall_back,
    track_degraded,
)
from services.llm.models import LLMMessage, LLMStreamChunk
from services.llm.outbound import get_outbound_filter, register_outbound_filter
from services.llm.providers.local import LocalLLMProvider
from services.llm.providers.openai import OpenAIProvider
from services.llm.usage import (
    CHAT,
    Meter,
    MeteredProvider,
    UsageContext,
    bind_usage,
    configure_meter,
)
from services.rag.presenter import AssistantReply, ReplyKind
from sqlalchemy.orm import Session
from test_llm_usage import MSGS, NOW, PRICE, USER, Scripted, _chunks, _spend, _user
from usage_fakes import InMemoryLedger

from app.auth.dependencies import get_current_user
from app.client.router import get_chat_provider, get_intake_provider
from app.client.schemas import IntakeResponse
from app.credits.charging import QuestionCharge, get_question_charge
from app.db.models import Conversation
from app.db.session import get_db
from app.main import app


@pytest.fixture
def meter():
    m = Meter(InMemoryLedger(), prices={"gpt-x": PRICE}, clock=lambda: NOW)
    configure_meter(m)
    yield m
    configure_meter(None)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def breaker(clock):
    return CircuitBreaker(threshold=3, window=60, cooldown=60, clock=clock)


def _pair(breaker, primary_answers=(), local_answers=("محلي",), **kw):
    primary = Scripted(name="openai", model="gpt-x", answers=list(primary_answers))
    local = Scripted(name="local", model="qwen2.5:7b", answers=list(local_answers))
    for key, value in kw.items():
        setattr(primary if key == "primary_chunks" else local, "chunks", value)
    context = UsageContext(user_id=USER, purpose=CHAT)
    provider = FallbackProvider(
        MeteredProvider(primary, context), MeteredProvider(local, context), breaker
    )
    return provider, primary, local


def _rows(meter):
    return [
        (e.provider, e.model, e.outcome, e.cost_usd_micros)
        for e in meter.ledger.entries
    ]


# --- which failures fall back -------------------------------------------------------

FALLS_BACK = [
    ProviderUnavailableError("HTTP 503"),
    ProviderTimeoutError("timed out"),  # also the total deadline
    ProviderRateLimitedError("HTTP 429"),
    BudgetExceededError(BudgetExceededError.BUDGET_EXCEEDED, 60),
    OutboundBlockedError("redaction failed"),
    ProviderAuthError("HTTP 401"),
    LLMConfigurationError("no price"),
    ModelNotFoundError("HTTP 404"),
    LLMProviderError("No choices returned from OpenAI"),  # also non-JSON bodies
]
NEVER = [
    BudgetExceededError(BudgetExceededError.USER_LIMIT_REACHED, 60),
    InvalidPromptError("HTTP 400"),
    ProviderRefusalError("safety refusal"),
    OutputValidationError("json", ["bad"]),
    ValueError("our own bug"),
]


class _CutShort:
    """A response whose body ends early, as when the connection drops."""

    def __init__(self, lines=()):
        self.lines = list(lines)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, *_args):
        raise http.client.IncompleteRead(b'{"choi')

    def __iter__(self):
        yield from self.lines
        raise http.client.IncompleteRead(b"")


@pytest.mark.parametrize("attempts", [1, 2])
def test_a_body_cut_short_is_unavailable_and_retried(monkeypatch, attempts) -> None:
    calls = []

    def urlopen(_request, timeout):
        calls.append(timeout)
        return _CutShort()

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    provider = LocalLLMProvider(max_attempts=attempts, retry_backoff=0)
    with pytest.raises(ProviderUnavailableError) as raised:
        provider.generate(MSGS)
    assert should_fall_back(raised.value)
    assert len(calls) == attempts


def test_a_stream_cut_short_is_unavailable(monkeypatch) -> None:
    line = b'data: {"choices": [{"delta": {"content": "x"}}]}\n'
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda _request, timeout: _CutShort([line])
    )
    chunks = LocalLLMProvider().stream(MSGS)
    assert next(chunks).delta == "x"
    with pytest.raises(ProviderUnavailableError, match="cut short"):
        next(chunks)


def test_trackers_nest_and_all_see_the_fallback(meter, breaker) -> None:
    provider, _, _ = _pair(breaker, [ProviderUnavailableError("HTTP 503")])
    with track_degraded() as outer:
        with track_degraded() as inner:
            provider.generate(MSGS)
        with track_degraded() as after:
            pass
    assert (outer.used, inner.used, after.used) == (True, True, False)


@pytest.mark.parametrize("exc", FALLS_BACK, ids=lambda e: type(e).__name__)
def test_these_failures_fall_back(meter, breaker, exc) -> None:
    assert should_fall_back(exc)
    provider, primary, local = _pair(breaker, [exc])
    with track_degraded() as degraded:
        response = provider.generate(MSGS)
    assert (response.content, response.provider) == ("محلي", "local")
    assert degraded.used
    # Each attempt has its own row: OpenAI's failure (a timeout may still be
    # billed, so it is estimated), then the free local call.
    assert [r[:3] for r in _rows(meter)] == [
        ("openai", "gpt-x", "error"),
        ("local", "qwen2.5:7b", "ok"),
    ]
    assert _rows(meter)[-1][3] == 0


@pytest.mark.parametrize("exc", NEVER, ids=lambda e: type(e).__name__)
def test_these_failures_never_fall_back(meter, breaker, exc) -> None:
    assert not should_fall_back(exc)
    provider, primary, local = _pair(breaker, [exc])
    with track_degraded() as degraded, pytest.raises(type(exc)):
        provider.generate(MSGS)
    assert local.calls == 0 and not degraded.used
    assert breaker.state == CLOSED


@pytest.mark.parametrize(
    ("url", "private"),
    [
        ("http://localhost:11434", True),
        ("http://127.0.0.1:11434/v1", True),
        ("http://[::1]:11434", True),
        ("http://10.0.0.5:11434", True),
        ("http://192.168.1.20", True),
        ("http://172.16.0.2:11434", True),
        ("http://ollama:11434", False),  # a hostname could resolve anywhere
        ("https://gpu.example.com", False),
        ("http://8.8.8.8:11434", False),
        ("http://localhost.example.com", False),
        ("http://169.254.169.254", False),  # link-local
        ("http://0.0.0.0:11434", False),
        ("http://[::]:11434", False),
        (None, False),
        ("", False),
    ],
)
def test_only_a_local_or_private_address_is_private(url, private) -> None:
    assert is_private_base(url) is private


def test_the_team_budget_falls_back_but_the_users_day_does_not(meter, breaker) -> None:
    meter.monthly_budget_micros = 1000
    _spend(meter, 1000)
    provider, primary, local = _pair(breaker, ["أونلاين"])
    assert provider.generate(MSGS).content == "محلي"  # local is free: not capped
    assert primary.calls == 0  # the Meter refused before anything was sent

    meter.user_daily_token_limit = 10
    _spend(meter, 0, user=USER, tokens=10)
    provider, primary, local = _pair(CircuitBreaker(), ["أونلاين"])
    with pytest.raises(BudgetExceededError) as caught:
        provider.generate(MSGS)
    assert caught.value.code == "user_limit_reached"
    assert local.calls == 0


def test_when_the_fallback_fails_too_the_primarys_error_is_raised(
    meter, breaker
) -> None:
    provider, _, _ = _pair(
        breaker, [ProviderUnavailableError("503")], [ProviderUnavailableError("down")]
    )
    with (
        track_degraded() as degraded,
        pytest.raises(ProviderUnavailableError) as caught,
    ):
        provider.generate(MSGS)
    assert str(caught.value) == "503" and not degraded.used


@pytest.mark.anyio
async def test_async_generate_falls_back(meter, breaker) -> None:
    provider, _, _ = _pair(breaker, [ProviderTimeoutError("deadline")])
    with track_degraded() as degraded:
        response = await provider.agenerate(MSGS)
    assert response.provider == "local" and degraded.used


# --- the local model gets the original text -----------------------------------------


class Placeholders:
    """An outbound filter that swaps the name for a placeholder."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def prepare(self, messages):
        if self.fail:
            raise RuntimeError("store down")
        swapped = [
            m.model_copy(update={"content": m.content.replace("أحمد", "[PERSON_1]")})
            for m in messages
        ]
        return SimpleNamespace(
            messages=swapped,
            restore=lambda t: t.replace("[PERSON_1]", "أحمد"),
            restore_stream=lambda deltas: deltas,
        )


class DownOpenAI(OpenAIProvider):
    """The real OpenAI provider (outbound filter included) with the HTTP down."""

    sent: list[LLMMessage] | None = None

    def _build_payload(self, messages, parameters=None):
        DownOpenAI.sent = list(messages)
        return super()._build_payload(messages, parameters)

    def _with_retries(self, call):
        raise ProviderUnavailableError("HTTP 503")


@pytest.fixture
def placeholders():
    before = get_outbound_filter()
    yield register_outbound_filter
    register_outbound_filter(before)


TEXT = [LLMMessage.system("أنت مساعد"), LLMMessage.user("موكلي أحمد فُصل من عمله")]


@pytest.mark.parametrize("fail", [False, True], ids=["openai_down", "filter_blocks"])
def test_the_fallback_gets_the_original_messages(
    meter, breaker, placeholders, fail
) -> None:
    placeholders(Placeholders(fail=fail))
    seen = []

    class Local(Scripted):
        def generate(self, messages, parameters=None):
            seen.extend(messages)
            return super().generate(messages, parameters)

    openai = DownOpenAI(model_name="gpt-x", api_key="k")
    context = UsageContext(user_id=USER, purpose=CHAT)
    local = Local(name="local", model="qwen", answers=["أحمد له حقوق"])
    provider = FallbackProvider(
        MeteredProvider(openai, context),
        MeteredProvider(local, context),
        breaker,
    )
    response = provider.generate(TEXT)
    if not fail:  # OpenAI was given the placeholder, never the name
        assert "[PERSON_1]" in DownOpenAI.sent[1].content
    assert seen == TEXT  # the local model: the original, no placeholders
    assert response.content == "أحمد له حقوق"  # nothing restored over it
    # The blocked filter falls back but is not the provider's fault.
    assert breaker.state == CLOSED and breaker._failures == ([] if fail else [1000.0])


def test_the_stream_fallback_gets_the_original_messages(
    meter, breaker, placeholders
) -> None:
    placeholders(Placeholders())
    seen = []

    class Local(Scripted):
        def stream(self, messages, parameters=None):
            seen.extend(messages)
            yield from super().stream(messages, parameters)

    local = Local(name="local", model="qwen", chunks=_chunks(2))
    provider = FallbackProvider(
        MeteredProvider(DownOpenAI(model_name="gpt-x", api_key="k")),
        MeteredProvider(local),
        breaker,
    )
    assert [c.delta for c in provider.stream(TEXT) if c.delta] == ["كلمة0 ", "كلمة1 "]
    assert seen == TEXT


# --- streaming ----------------------------------------------------------------------


def test_a_stream_falls_back_before_its_first_chunk(meter, breaker) -> None:
    provider, _, _ = _pair(
        breaker,
        primary_chunks=[ProviderUnavailableError("503")],
        local_chunks=_chunks(2),
    )
    with track_degraded() as degraded:
        text = [c.delta for c in provider.stream(MSGS)]
    assert text == ["كلمة0 ", "كلمة1 ", ""] and degraded.used
    assert [r[:3] for r in _rows(meter)] == [
        ("openai", "gpt-x", "error"),
        ("local", "qwen2.5:7b", "ok"),
    ]


def test_a_stream_never_switches_after_its_first_chunk(meter, breaker) -> None:
    provider, _, local = _pair(
        breaker,
        primary_chunks=[LLMStreamChunk(delta="أول "), ProviderUnavailableError("503")],
        local_chunks=_chunks(2),
    )
    got = []
    with track_degraded() as degraded, pytest.raises(ProviderUnavailableError):
        for chunk in provider.stream(MSGS):
            got.append(chunk.delta)
    assert got == ["أول "] and local.calls == 0 and not degraded.used


def test_answers_dropped_after_the_first_chunk_open_the_breaker(meter, breaker) -> None:
    """Review fix: OpenAI that starts every answer and then drops it opens the
    breaker, so the local model takes over the next answers (never this one)."""
    for _ in range(3):
        provider, _, local = _pair(
            breaker,
            primary_chunks=[
                LLMStreamChunk(delta="أول "),
                ProviderUnavailableError("503"),
            ],
            local_chunks=_chunks(1),
        )
        with pytest.raises(ProviderUnavailableError):
            list(provider.stream(MSGS))
        assert local.calls == 0
    assert breaker.state == OPEN
    provider, _, local = _pair(breaker, local_chunks=_chunks(1))
    assert [c.delta for c in provider.stream(MSGS)] == ["كلمة0 ", ""]


def test_a_stream_closes_the_breaker_only_once_it_ends(meter, breaker) -> None:
    breaker.failure(ProviderUnavailableError("503"))
    provider, _, _ = _pair(breaker, primary_chunks=_chunks(2))
    chunks = provider.stream(MSGS)
    next(chunks)
    assert breaker._failures  # the first chunk alone proves nothing
    list(chunks)
    assert breaker.state == CLOSED and breaker._failures == []


@pytest.mark.anyio
async def test_async_answers_dropped_after_the_first_chunk_open_the_breaker(
    meter, breaker
) -> None:
    for _ in range(3):
        provider, _, local = _pair(
            breaker,
            primary_chunks=[LLMStreamChunk(delta="أول "), ProviderTimeoutError("t")],
            local_chunks=_chunks(1),
        )
        with pytest.raises(ProviderTimeoutError):
            async for _chunk in provider.astream(MSGS):
                pass
        assert local.calls == 0
    assert breaker.state == OPEN


@pytest.mark.anyio
async def test_an_async_stream_falls_back_only_before_the_first_chunk(
    meter, breaker
) -> None:
    provider, _, _ = _pair(
        breaker, primary_chunks=[ProviderTimeoutError("t")], local_chunks=_chunks(1)
    )
    with track_degraded() as degraded:
        text = [c.delta async for c in provider.astream(MSGS)]
    assert text == ["كلمة0 ", ""] and degraded.used

    provider, _, local = _pair(
        CircuitBreaker(),
        primary_chunks=[LLMStreamChunk(delta="أول "), ProviderTimeoutError("t")],
        local_chunks=_chunks(1),
    )
    got = []
    with pytest.raises(ProviderTimeoutError):
        async for chunk in provider.astream(MSGS):
            got.append(chunk.delta)
    assert got == ["أول "] and local.calls == 0


# --- the breaker --------------------------------------------------------------------


def test_the_breaker_opens_half_opens_and_closes(meter, breaker, clock) -> None:
    down = [ProviderUnavailableError("503")] * 3
    provider, primary, local = _pair(breaker, down + ["أونلاين"], ["م"] * 5)
    for _ in range(3):
        provider.generate(MSGS)
    assert breaker.state == OPEN and primary_skipped(provider)

    provider.generate(MSGS)  # skipped: OpenAI isn't tried during the cool-down
    assert primary.calls == 3 and local.calls == 4

    clock.now += 60  # cool-down over: one probe
    assert not primary_skipped(provider)
    assert provider.generate(MSGS).content == "أونلاين"
    assert breaker.state == CLOSED and primary.calls == 4


def test_a_failed_probe_opens_it_again(breaker, clock) -> None:
    for _ in range(3):
        breaker.failure(ProviderUnavailableError("503"))
    clock.now += 60
    assert breaker.allow_primary() and breaker.state == HALF_OPEN
    assert not breaker.allow_primary()  # one probe at a time
    breaker.failure(ProviderTimeoutError("t"))
    assert breaker.state == OPEN and breaker.is_open()
    clock.now += 59
    assert not breaker.allow_primary()


def test_only_consecutive_failures_within_the_window_count(breaker, clock) -> None:
    breaker.failure(ProviderUnavailableError("503"))
    breaker.failure(ProviderUnavailableError("503"))
    clock.now += 61
    breaker.failure(ProviderUnavailableError("503"))
    assert breaker.state == CLOSED
    breaker.success()
    breaker.failure(ProviderUnavailableError("503"))
    breaker.failure(ProviderUnavailableError("503"))
    assert breaker.state == CLOSED


def test_the_budget_keeps_it_open_until_the_meter_says_ok(
    meter, breaker, clock
) -> None:
    meter.monthly_budget_micros = 1000
    _spend(meter, 1000)
    provider, primary, local = _pair(breaker, ["أونلاين"], ["م"] * 5)
    provider.generate(MSGS)
    assert breaker.state == OPEN  # at once, not after three
    for _ in range(3):
        clock.now += 60
        provider.generate(MSGS)  # each probe: refused by the Meter, nothing sent
        assert breaker.state == OPEN
    assert primary.calls == 0

    meter.monthly_budget_micros = 10_000  # the budget was raised
    clock.now += 60
    assert provider.generate(MSGS).content == "أونلاين"
    assert breaker.state == CLOSED


def test_a_bad_request_during_a_probe_lets_the_next_call_probe(
    meter, breaker, clock
) -> None:
    for _ in range(3):
        breaker.failure(ProviderUnavailableError("503"))
    clock.now += 60
    provider, _, _ = _pair(breaker, [InvalidPromptError("400")])
    with pytest.raises(InvalidPromptError):
        provider.generate(MSGS)
    assert breaker.allow_primary()


# --- the factory --------------------------------------------------------------------


def _settings(**kw):
    base = dict(
        llm_provider="openai",
        openai_model="gpt-x",
        openai_api_key="k",
        llm_allow_unredacted=True,
        llm_model="qwen2.5:7b",
        llm_api_base="http://10.0.0.7:11434",
        llm_fallback_provider=None,
    )
    return SimpleNamespace(**{**base, **kw})


def test_no_fallback_configured_is_the_metered_provider_as_before() -> None:
    assert type(get_llm_provider(_settings())) is MeteredProvider
    # Only with openai: a local primary needs no fallback.
    local = get_llm_provider(
        _settings(llm_provider="local", llm_fallback_provider="local")
    )
    assert type(local) is MeteredProvider


def test_the_factory_builds_the_fallback_with_one_shared_breaker() -> None:
    reset_breaker()
    try:
        first = get_llm_provider(_settings(llm_fallback_provider="local"))
        second = get_llm_provider(_settings(llm_fallback_provider="local"))
        assert isinstance(first, FallbackProvider)
        assert (first.name, first.model_name) == ("openai", "gpt-x")
        assert (first.fallback.name, first.fallback.model_name) == (
            "local",
            "qwen2.5:7b",
        )
        assert first.fallback.api_base == "http://10.0.0.7:11434"
        assert first.breaker is second.breaker
        bound = bind_usage(first, user_id=USER, purpose=CHAT)
        assert (
            bound.primary.context
            == bound.fallback.context
            == UsageContext(user_id=USER, purpose=CHAT)
        )
        assert bound.breaker is first.breaker
        unset = get_llm_provider(
            _settings(llm_fallback_provider="local", llm_api_base=None)
        )
        assert unset.fallback.api_base == "http://localhost:11434"
    finally:
        reset_breaker()


@pytest.mark.parametrize(
    "base", ["https://gpu.example.com", "http://ollama:11434", "http://8.8.8.8"]
)
@pytest.mark.parametrize("breaker_open", [False, True], ids=["closed", "open"])
def test_client_text_never_goes_to_a_fallback_off_our_network(
    meter, base, breaker_open
) -> None:
    """SCRUM-487 review: the fallback gets unredacted text, so to anything but
    a local or private address there is no fallback at all: OpenAI's 503 is
    the caller's error, open breaker or not, and nothing reaches the local
    model."""
    from services.llm.providers.local import LocalLLMProvider

    settings = _settings(llm_fallback_provider="local", llm_api_base=base)
    reset_breaker()
    try:
        if breaker_open:  # as if the private fallback had been answering
            private = get_llm_provider(_settings(llm_fallback_provider="local"))
            private.breaker.failure(
                BudgetExceededError(BudgetExceededError.BUDGET_EXCEEDED, 60)
            )
            assert private.breaker.state == OPEN
        provider = get_llm_provider(settings)
        assert type(provider) is MeteredProvider
        down = ProviderUnavailableError("HTTP 503")
        with (
            patch.object(OpenAIProvider, "generate", side_effect=down) as online,
            patch.object(LocalLLMProvider, "generate") as local,
            pytest.raises(ProviderUnavailableError),
        ):
            provider.generate(MSGS)
        assert online.call_count == 1 and local.call_count == 0
    finally:
        reset_breaker()


def test_the_setting_accepts_only_local() -> None:
    from app.core.config import Settings

    assert Settings(llm_fallback_provider="LOCAL").llm_fallback_provider == "local"
    assert Settings(llm_fallback_provider="").llm_fallback_provider is None
    with pytest.raises(ValueError):
        Settings(llm_fallback_provider="openai")


def test_the_settings_refuse_a_fallback_off_our_network() -> None:
    from app.core.config import Settings

    with pytest.raises(ValueError, match="unredacted client text"):
        Settings(
            llm_provider="openai",
            llm_fallback_provider="local",
            llm_api_base="https://gpu.example.com",
        )


# --- what the user sees -------------------------------------------------------------


@pytest.fixture
def api(meter):
    db = Mock(spec=Session)
    user = _user("client")
    db.get.return_value = None
    db.scalar.return_value = Conversation(id=uuid.uuid4(), user_id=user.id, type="qa")
    charge = Mock(spec=QuestionCharge)
    charge.charge.return_value = 4
    charge.settle.return_value = 4
    state = SimpleNamespace(db=db, user=user, charge=charge, provider=None)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_question_charge] = lambda: charge
    for dep in (get_chat_provider, get_intake_provider):
        app.dependency_overrides[dep] = lambda: state.provider
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            configure_meter(meter)  # startup installed its own
            state.client = client
            yield state
    finally:
        app.dependency_overrides.clear()


async def _fake_ask(db, **kw):
    await kw["provider"].agenerate(MSGS)
    return uuid.uuid4(), AssistantReply(kind=ReplyKind.ANSWERED)


async def _fake_stream(db, **kw):
    yield {"type": "started", "conversation_id": str(uuid.uuid4())}
    # In a task, as ask_stream runs the model: the mark still reaches the route.
    await asyncio.create_task(kw["provider"].agenerate(MSGS))
    yield {
        "type": "reply",
        "reply": AssistantReply(kind=ReplyKind.ANSWERED).model_dump(mode="json"),
    }


@pytest.mark.parametrize("down", [True, False], ids=["degraded", "normal"])
def test_chat_says_when_the_local_model_answered(api, breaker, down) -> None:
    api.provider, _, _ = _pair(
        breaker, [ProviderUnavailableError("503")] if down else ["ok"]
    )
    with patch("app.client.router.ask", _fake_ask):
        resp = api.client.post("/client/chat", json={"question": "سؤال قانوني"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["degraded"], body["notice_ar"]) == (
        (True, NOTICE_AR) if down else (False, None)
    )
    # A degraded answer is a real answer: one credit, not given back.
    api.charge.charge.assert_called_once()
    assert [c.args[0] for c in api.charge.settle.call_args_list] == [ReplyKind.ANSWERED]


def _events(resp):
    return [json.loads(line) for line in resp.text.strip().splitlines()]


def test_the_stream_says_it_in_started_and_reply(api, breaker, clock) -> None:
    api.provider, _, _ = _pair(
        breaker, [ProviderUnavailableError("503")] * 4, ["م"] * 4
    )
    with patch("app.client.router.ask_stream", _fake_stream):
        started, reply = _events(
            api.client.post("/client/chat/stream", json={"question": "سؤال"})
        )
    assert (started["degraded"], started["notice_ar"]) == (False, None)  # not known yet
    assert (reply["degraded"], reply["notice_ar"]) == (True, NOTICE_AR)
    assert reply["credits_remaining"] == 4

    for _ in range(2):
        breaker.failure(ProviderUnavailableError("503"))
    assert breaker.state == OPEN  # now it is known up front
    with patch("app.client.router.ask_stream", _fake_stream):
        started, reply = _events(
            api.client.post("/client/chat/stream", json={"question": "سؤال"})
        )
    assert (started["degraded"], reply["degraded"]) == (True, True)


def test_a_normal_stream_is_not_degraded(api, breaker) -> None:
    api.provider, _, _ = _pair(breaker, ["ok"])
    with patch("app.client.router.ask_stream", _fake_stream):
        started, reply = _events(
            api.client.post("/client/chat/stream", json={"question": "سؤال"})
        )
    assert (started["degraded"], reply["degraded"], reply["notice_ar"]) == (
        False,
        False,
        None,
    )


@pytest.mark.parametrize("down", [True, False], ids=["degraded", "normal"])
def test_an_intake_turn_says_it(api, breaker, down) -> None:
    api.provider, _, _ = _pair(
        breaker, [ProviderRateLimitedError("429")] if down else ["ok"]
    )
    wf = SimpleNamespace(id=uuid.uuid4(), state={}, conversation_id=uuid.uuid4())

    async def fake_turn(db, provider, *a, **kw):
        await provider.agenerate(MSGS)  # the turn, or the case summary after it
        return wf, None

    shown = IntakeResponse.model_validate(
        {
            "id": wf.id,
            "kind": "intake",
            "status": "running",
            "phase": "INTAKE",
            "conversation_id": None,
            "context_source": None,
            "context_messages": [],
            "fields": {},
            "turns": [],
            "complete": False,
            "approved_at": None,
            "created_at": "2026-12-18T10:00:00Z",
            "request": None,
            "previous_requests": [],
        }
    )
    with (
        patch("app.client.router._owned_intake", return_value=wf),
        patch("app.client.router.close_if_abandoned", return_value=wf),
        patch("app.client.router.take_turn", fake_turn),
        patch("app.client.router._intake_response", return_value=shown),
    ):
        resp = api.client.post(
            f"/client/intakes/{wf.id}/turns", json={"content": "نعم"}
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["degraded"], body["notice_ar"]) == (
        (True, NOTICE_AR) if down else (False, None)
    )


def test_with_a_fallback_the_month_cap_doesnt_refuse_up_front(
    api, meter, breaker
) -> None:
    meter.monthly_budget_micros = 1000
    _spend(meter, 1000)
    meter.free_fallback = True
    api.provider, _, _ = _pair(breaker, ["أونلاين"])
    with patch("app.client.router.ask", _fake_ask):
        resp = api.client.post("/client/chat", json={"question": "سؤال قانوني"})
    assert resp.status_code == 200 and resp.json()["degraded"] is True

    meter.free_fallback = False  # no fallback: refused before anything, as before
    with patch("app.client.router.ask", _fake_ask):
        resp = api.client.post("/client/chat", json={"question": "سؤال قانوني"})
    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "budget_exceeded"


def test_an_unreachable_fallback_is_a_warning_at_startup(caplog) -> None:
    from services.llm import fallback

    class Down(Scripted):
        async def health_check(self):
            return False

    started = []
    with patch.object(
        fallback.threading,
        "Thread",
        lambda target, **kw: started.append(target) or Mock(),
    ):
        fallback.warn_if_unreachable(Down(name="local", model="qwen"))
    started[0]()  # what the background thread runs: it never raises
    assert "LLM fallback local (qwen) is not reachable" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("call", ["agenerate", "astream"])
async def test_a_cancelled_probe_lets_the_next_call_probe(meter, breaker, clock, call):
    """Review fix: a client that disconnects mid-probe can't leave the breaker
    half-open forever (OpenAI would never be tried again)."""
    for _ in range(3):
        breaker.failure(ProviderUnavailableError("503"))
    clock.now += 60

    class Hangs(Scripted):
        async def agenerate(self, messages, parameters=None):
            await asyncio.sleep(10)

        async def astream(self, messages, parameters=None):
            await asyncio.sleep(10)
            yield LLMStreamChunk(delta="x")

    provider = FallbackProvider(
        MeteredProvider(Hangs(name="openai", model="gpt-x")),
        MeteredProvider(Scripted(name="local", model="qwen")),
        breaker,
    )

    async def run():
        if call == "agenerate":
            await provider.agenerate(MSGS)
        else:
            async for _ in provider.astream(MSGS):
                pass

    task = asyncio.create_task(run())
    await asyncio.sleep(0.01)
    assert breaker.state == HALF_OPEN
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert breaker.allow_primary()  # the next call probes again


# --- admin diagnostics (review fix) ---------------------------------------------------


@pytest.fixture
def admin_llm():
    from app.llm.router import get_health_provider, get_provider

    def use(provider):
        app.dependency_overrides[get_provider] = lambda: provider
        app.dependency_overrides[get_health_provider] = lambda: provider

    app.dependency_overrides[get_current_user] = lambda: _user("admin")
    yield use
    app.dependency_overrides.clear()


def test_llm_health_shows_an_openai_outage_behind_an_up_fallback(
    meter, breaker, admin_llm
):
    class Down(Scripted):
        async def health_check(self):
            return False

    context = UsageContext(user_id=USER, purpose=CHAT)
    admin_llm(
        FallbackProvider(
            MeteredProvider(Down(name="openai", model="gpt-x"), context),
            MeteredProvider(Scripted(name="local", model="qwen2.5:7b"), context),
            breaker,
        )
    )
    data = TestClient(app).get("/llm/health").json()
    assert (data["provider"], data["healthy"], data["status"]) == (
        "openai",
        False,
        "unreachable",
    )
    assert data["fallback"] == {
        "provider": "local",
        "model": "qwen2.5:7b",
        "healthy": True,
    }


@pytest.mark.parametrize("streaming", [False, True])
def test_llm_trial_never_answers_from_the_fallback(
    meter, breaker, admin_llm, streaming
):
    provider, primary, local = _pair(
        breaker,
        [ProviderAuthError("HTTP 401")],
        primary_chunks=[ProviderAuthError("HTTP 401")],
        local_chunks=_chunks(),
    )
    admin_llm(provider)
    resp = TestClient(app).post(
        "/llm/trial", json={"prompt": "سؤال", "streaming": streaming}
    )
    assert resp.status_code == 503
    assert local.calls == 0
