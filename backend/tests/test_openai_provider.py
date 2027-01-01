"""OpenAI provider, retries, outbound filter and the locked /llm (SCRUM-526).

No network and no real waiting: ``urllib.request.urlopen`` is replaced by a
fake that answers from a script, and the provider's clock is a fake one that
only moves when a request "takes" time or the provider sleeps.
"""

import http.client
import io
import json
import logging
import types
import urllib.error
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from services.llm import outbound
from services.llm.exceptions import (
    InvalidPromptError,
    LLMConfigurationError,
    LLMProviderError,
    ModelUnverifiedError,
    OutboundBlockedError,
    ProviderAuthError,
    ProviderRateLimitedError,
    ProviderTimeoutError,
)
from services.llm.factory import get_llm_provider
from services.llm.models import LLMMessage, LLMParameters
from services.llm.providers import local as local_module
from services.llm.providers.local import LocalLLMProvider
from services.llm.providers.mock import MockLLMProvider
from services.llm.providers.openai import OpenAIProvider
from services.llm.structured import FailureKind, generate_structured
from services.rag import chat as chat_svc
from sqlalchemy.orm import Session

import app.main as app_main
from app.auth.dependencies import get_current_user
from app.client.router import get_answer_cache, get_chat_embedder, get_chat_provider
from app.core.config import Settings, get_settings
from app.credits.charging import QuestionCharge, get_question_charge
from app.db.models import User
from app.db.session import get_db
from app.llm.router import get_health_provider, get_provider
from app.main import app

KEY = "sk-test-SECRET-key-123"
NAME = "أحمد محمود"
PLACEHOLDER = "[NAME_1]"


# --- fakes -------------------------------------------------------------------


class _Response(io.BytesIO):
    """An HTTP response: ``read()`` for JSON, iteration for SSE lines."""

    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


def _http_error(
    code: int, retry_after: str | None = None, body: bytes | None = None
) -> urllib.error.HTTPError:
    if body is None:
        body = json.dumps({"error": {"message": f"key {KEY}"}}).encode()
    headers = {"Retry-After": retry_after} if retry_after else {}
    return urllib.error.HTTPError(  # type: ignore[arg-type]
        "https://x", code, "err", headers, io.BytesIO(body)
    )


# What OpenAI answers when a restricted key may not read models.
NO_MODEL_READ = (
    "You have insufficient permissions for this operation. Missing scopes: "
    "api.model.read. Check that you have the correct role in your organization "
    f"(Reader, Writer, Owner) and project (Member, Owner). Key {KEY}"
)


def _forbidden(code: str | None, message: str | None) -> urllib.error.HTTPError:
    error = {"message": message, "type": "invalid_request_error", "code": code}
    return _http_error(403, body=json.dumps({"error": error}).encode())


def _is_timeout(exc) -> bool:
    return isinstance(exc, TimeoutError) or isinstance(
        getattr(exc, "reason", None), TimeoutError
    )


def _completion(content: str) -> bytes:
    return json.dumps(
        {
            "model": "gpt-test",
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
        }
    ).encode()


def _sse(*deltas: str) -> bytes:
    lines = [
        {"choices": [{"delta": {"content": d}, "finish_reason": None}]} for d in deltas
    ]
    lines.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    # include_usage: one last chunk with no choices and the usage.
    lines.append(
        {
            "choices": [],
            "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
        }
    )
    out = "".join(f"data: {json.dumps(x, ensure_ascii=False)}\n\n" for x in lines)
    return (out + "data: [DONE]\n\n").encode()


@dataclass
class Net:
    """Scripted ``urlopen`` and a fake clock.

    Each call takes the next outcome: bytes, an error, or ``(seconds, outcome)``
    for a slow answer. A timeout error takes the whole attempt timeout.
    """

    outcomes: list = field(default_factory=list)
    requests: list = field(default_factory=list)
    sleeps: list = field(default_factory=list)
    now: float = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def urlopen(self, req, timeout=None):
        self.requests.append(req)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, tuple):
            seconds, outcome = outcome
            self.now += seconds
        elif _is_timeout(outcome):
            self.now += timeout
        if isinstance(outcome, BaseException):
            raise outcome
        return _Response(outcome)

    def body(self, i: int = -1) -> dict:
        return json.loads(self.requests[i].data)


@pytest.fixture
def net(monkeypatch) -> Net:
    fake = Net()
    monkeypatch.setattr("urllib.request.urlopen", fake.urlopen)
    clock = types.SimpleNamespace(monotonic=fake.monotonic, sleep=fake.sleep)
    monkeypatch.setattr(local_module, "time", clock)
    return fake


@pytest.fixture(autouse=True)
def no_filter(monkeypatch):
    """Each test starts with no outbound filter registered."""
    monkeypatch.setattr(outbound, "_filter", None)
    monkeypatch.setattr(outbound, "_warned", False)


def _provider(**kwargs) -> OpenAIProvider:
    defaults = {
        "model_name": "gpt-test",
        "api_key": KEY,
        "allow_unredacted": True,
        "max_attempts": 3,
    }
    return OpenAIProvider(**(defaults | kwargs))


def _settings(**kwargs) -> Settings:
    defaults = {
        "database_url": "postgresql://test:test@localhost:5432/test",
        "jwt_secret_key": "abcdefgh" * 4,
        "llm_provider": "openai",
        "openai_api_key": KEY,
        "openai_model": "gpt-test",
        "llm_allow_unredacted": False,
    }
    return Settings(**(defaults | kwargs))


class Redactor:
    """Test filter: swaps the client's name for a placeholder and back."""

    def __init__(self) -> None:
        self.seen: list[list[LLMMessage]] = []

    def prepare(self, messages):
        self.seen.append(messages)
        return _RedactedCall(
            [
                m.model_copy(update={"content": m.content.replace(NAME, PLACEHOLDER)})
                for m in messages
            ]
        )


@dataclass
class _RedactedCall:
    messages: list[LLMMessage]

    def restore(self, text: str) -> str:
        return text.replace(PLACEHOLDER, NAME)

    def restore_stream(self, deltas: Iterator[str]) -> Iterator[str]:
        # Hold text back while a placeholder may be split across pieces.
        pending = ""
        for delta in deltas:
            pending += delta
            cut = pending.rfind("[")
            if cut == -1 or "]" in pending[cut:]:
                yield self.restore(pending)
                pending = ""
            else:
                yield self.restore(pending[:cut])
                pending = pending[cut:]
        yield self.restore(pending)


MESSAGES = [
    LLMMessage.system("أنت مساعد قانوني."),
    LLMMessage.user(f"اسمي {NAME}"),
    LLMMessage.assistant(f"أهلاً {NAME}"),
    LLMMessage.user("ما مدة الإخطار؟"),
]


# --- success and streaming ----------------------------------------------------


def test_generate_success(net) -> None:
    net.outcomes = [_completion("مرحبا")]
    resp = _provider().generate([LLMMessage.user("قل مرحبا")])

    assert resp.content == "مرحبا"
    assert resp.provider == "openai"
    assert (resp.usage.prompt_tokens, resp.usage.total_tokens) == (11, 14)
    req = net.requests[0]
    assert req.full_url == "https://api.openai.com/v1/chat/completions"
    assert req.get_header("Authorization") == f"Bearer {KEY}"
    assert net.body()["model"] == "gpt-test"
    assert "stream_options" not in net.body()


def test_stream_chunks_and_usage(net) -> None:
    net.outcomes = [_sse("مر", "حبا")]
    chunks = list(_provider().stream([LLMMessage.user("قل مرحبا")]))

    assert [c.delta for c in chunks[:-1]] == ["مر", "حبا"]
    last = chunks[-1]
    assert last.is_complete and last.finish_reason == "stop"
    assert (last.usage.prompt_tokens, last.usage.total_tokens) == (9, 13)
    assert net.body()["stream"] is True
    assert net.body()["stream_options"] == {"include_usage": True}


@pytest.mark.anyio
async def test_astream_works_like_local(net) -> None:
    net.outcomes = [_sse("أ", "ب")]
    chunks = [c async for c in _provider().astream([LLMMessage.user("س")])]
    assert "".join(c.delta for c in chunks) == "أب"
    assert chunks[-1].usage.total_tokens == 13


# --- retries and errors -------------------------------------------------------


def test_retries_429_and_5xx_then_succeeds(net) -> None:
    net.outcomes = [_http_error(429), _http_error(503), _completion("تم")]
    assert _provider().generate([LLMMessage.user("س")]).content == "تم"
    assert len(net.requests) == 3
    assert net.sleeps == [0.5, 1.0]  # exponential backoff


def test_stream_open_is_retried(net) -> None:
    net.outcomes = [_http_error(502), _sse("تم")]
    chunks = list(_provider().stream([LLMMessage.user("س")]))
    assert chunks[0].delta == "تم" and len(net.requests) == 2


@pytest.mark.parametrize(
    ("code", "error"),
    [(401, ProviderAuthError), (403, ProviderAuthError), (400, InvalidPromptError)],
)
def test_no_retry_on_4xx(net, code, error) -> None:
    net.outcomes = [_http_error(code), _completion("never")]
    with pytest.raises(error) as caught:
        _provider().generate([LLMMessage.user("س")])
    assert len(net.requests) == 1 and net.sleeps == []
    assert caught.value.retryable is False
    assert KEY not in str(caught.value)  # the error body is never quoted


def test_gives_up_after_max_attempts(net) -> None:
    net.outcomes = [_http_error(429)] * 2
    with pytest.raises(ProviderRateLimitedError) as caught:
        _provider(max_attempts=2).generate([LLMMessage.user("س")])
    assert len(net.requests) == 2
    assert caught.value.message_ar == "الخدمة مزدحمة حالياً. حاول مرة أخرى بعد دقيقة."


def test_timeout_is_a_domain_error_with_an_arabic_message(net) -> None:
    net.outcomes = [urllib.error.URLError(TimeoutError("timed out"))]
    with pytest.raises(ProviderTimeoutError) as caught:
        _provider().generate([LLMMessage.user("س")])
    # 30 s used, 30.5 s more would pass the 60 s deadline: no second attempt.
    assert len(net.requests) == 1 and net.now == 30
    err = caught.value
    assert err.code == "timeout" and err.retryable is True
    assert err.message_ar == "استغرق الرد وقتاً أطول من المعتاد. حاول مرة أخرى بعد قليل."


def test_local_provider_keeps_one_attempt_by_config(net) -> None:
    provider = get_llm_provider(_settings(llm_provider="ollama", llm_model="qwen"))
    assert type(provider.inner) is LocalLLMProvider and provider.max_attempts == 1
    net.outcomes = [_http_error(503)]
    with pytest.raises(LLMProviderError, match="local LLM provider"):
        provider.generate([LLMMessage.user("س")])
    assert len(net.requests) == 1


# --- secret and startup -------------------------------------------------------


def test_factory_builds_openai_from_config() -> None:
    provider = get_llm_provider(
        _settings(
            llm_allow_unredacted=True,
            openai_api_base="https://proxy.example/",
            llm_max_attempts=5,
        )
    )
    # SCRUM-484: the factory wraps every provider in the spending guard.
    assert isinstance(provider.inner, OpenAIProvider)
    assert provider.model_name == "gpt-test"
    assert provider.api_base == "https://proxy.example"
    assert provider.max_attempts == 5
    assert KEY not in repr(provider)
    assert KEY not in repr(_settings())  # SecretStr


@pytest.mark.parametrize("key", [None, ""])
def test_missing_key_is_a_configuration_error(key) -> None:
    with pytest.raises(LLMConfigurationError, match="OPENAI_API_KEY"):
        get_llm_provider(_settings(openai_api_key=key, llm_allow_unredacted=True))


def test_app_refuses_to_start_without_a_key(monkeypatch) -> None:
    monkeypatch.setattr(
        app_main, "settings", _settings(openai_api_key=None, llm_allow_unredacted=True)
    )
    with pytest.raises(LLMConfigurationError, match="OPENAI_API_KEY"):
        with TestClient(app):
            pass


def test_app_refuses_to_start_without_a_filter(monkeypatch) -> None:
    monkeypatch.setattr(app_main, "settings", _settings())
    with pytest.raises(OutboundBlockedError, match="LLM_ALLOW_UNREDACTED"):
        with TestClient(app):
            pass


def test_app_starts_with_a_filter(monkeypatch) -> None:
    priced = {"gpt-test": {"input_per_1m_usd": 1, "output_per_1m_usd": 2}}
    monkeypatch.setattr(
        app_main,
        "settings",
        _settings(model_warmup=False, llm_prices=priced, llm_monthly_budget_usd=5),
    )
    outbound.register_outbound_filter(Redactor())
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


@pytest.mark.parametrize(
    "spending",
    [
        {"llm_monthly_budget_usd": 5},  # no price for gpt-test
        {"llm_prices": {"gpt-test": {"input_per_1m_usd": 1, "output_per_1m_usd": 2}}},
    ],
)
def test_app_refuses_to_start_without_price_or_budget(monkeypatch, spending) -> None:
    """SCRUM-484: without both, the monthly cap could not be enforced."""
    monkeypatch.setattr(app_main, "settings", _settings(model_warmup=False, **spending))
    outbound.register_outbound_filter(Redactor())
    with pytest.raises(LLMConfigurationError, match="LLM_PRICES|LLM_MONTHLY_BUDGET"):
        with TestClient(app):
            pass


# --- outbound filter ----------------------------------------------------------


def test_refuses_to_send_without_a_filter(net) -> None:
    with pytest.raises(OutboundBlockedError):
        _provider(allow_unredacted=False)
    # Also at call time, e.g. if the filter is removed after startup.
    outbound.register_outbound_filter(Redactor())
    provider = _provider(allow_unredacted=False)
    outbound.register_outbound_filter(None)
    with pytest.raises(OutboundBlockedError):
        provider.generate([LLMMessage.user("س")])
    with pytest.raises(OutboundBlockedError):
        list(provider.stream([LLMMessage.user("س")]))
    assert net.requests == []


def test_filter_redacts_every_message_and_restores_the_reply(net) -> None:
    redactor = Redactor()
    outbound.register_outbound_filter(redactor)
    net.outcomes = [_completion(f"مرحبا {PLACEHOLDER}")]

    resp = _provider(allow_unredacted=False).generate(MESSAGES)

    assert resp.content == f"مرحبا {NAME}"
    assert redactor.seen == [MESSAGES]
    sent = net.body()["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert NAME not in json.dumps(sent, ensure_ascii=False)
    assert PLACEHOLDER in sent[1]["content"] and PLACEHOLDER in sent[2]["content"]


def test_filter_restores_a_stream_split_inside_a_placeholder(net) -> None:
    outbound.register_outbound_filter(Redactor())
    net.outcomes = [_sse("مرحبا [NA", "ME_1]، ", "تفضل")]

    chunks = list(_provider(allow_unredacted=False).stream(MESSAGES))

    text = "".join(c.delta for c in chunks)
    assert text == f"مرحبا {NAME}، تفضل"
    assert all(PLACEHOLDER not in c.delta and "[NA" not in c.delta for c in chunks)
    assert chunks[-1].is_complete and chunks[-1].usage.total_tokens == 13
    assert NAME not in json.dumps(net.body()["messages"], ensure_ascii=False)


def test_a_filter_that_raises_blocks_the_call(net) -> None:
    class Blocking:
        def prepare(self, messages):
            raise ValueError(f"cannot redact {NAME}")

    outbound.register_outbound_filter(Blocking())
    with pytest.raises(OutboundBlockedError) as caught:
        _provider(allow_unredacted=False).generate(MESSAGES)
    assert NAME not in str(caught.value)
    assert net.requests == []


def test_override_sends_unredacted_with_a_loud_warning(net, caplog) -> None:
    net.outcomes = [_completion("ok"), _completion("ok")]
    with caplog.at_level(logging.WARNING, logger="services.llm.outbound"):
        provider = _provider(allow_unredacted=True)
        provider.generate(MESSAGES)
        provider.generate(MESSAGES)
    assert NAME in net.body()["messages"][1]["content"]
    warnings = [r for r in caplog.records if "LLM_ALLOW_UNREDACTED" in r.message]
    assert len(warnings) == 1  # once per process, not per call


# --- chat stream error event --------------------------------------------------


@pytest.fixture
def chat_api():
    user = User(
        id=uuid.uuid4(), email="c@example.com", role="client", password_hash="h"
    )
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: Mock(spec=Session)
    app.dependency_overrides[get_chat_provider] = lambda: Mock()
    app.dependency_overrides[get_chat_embedder] = lambda: Mock()
    app.dependency_overrides[get_answer_cache] = lambda: None
    # Unlimited: these tests use a mock database (credits: SCRUM-542 tests).
    app.dependency_overrides[get_question_charge] = lambda: QuestionCharge(
        None, None, "k"
    )
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _events(resp) -> list[dict]:
    return [json.loads(line) for line in resp.text.splitlines() if line]


@pytest.mark.parametrize(
    ("raised", "code", "retryable"),
    [
        (
            ProviderTimeoutError("upstream timed out at https://api.openai.com"),
            "timeout",
            True,
        ),
        (ProviderAuthError(f"OpenAI rejected {KEY}"), "configuration_error", False),
        (RuntimeError("database exploded"), "temporarily_unavailable", True),
    ],
)
def test_chat_stream_ends_with_an_error_event(
    chat_api, raised, code, retryable
) -> None:
    with patch.object(chat_svc, "answer_question", side_effect=raised):
        resp = chat_api.post(
            "/client/chat/stream", json={"question": "ما مهلة الإخطار؟"}
        )

    assert resp.status_code == 200
    events = _events(resp)  # every line is valid JSON: the stream is not cut
    assert [e["type"] for e in events] == ["started", "error"]
    error = events[-1]["error"]
    assert set(error) == {"code", "message_ar", "retryable"}
    assert (error["code"], error["retryable"]) == (code, retryable)
    assert error["message_ar"] and error["message_ar"].isascii() is False
    assert str(raised) not in resp.text and KEY not in resp.text


# --- /llm is admin only -------------------------------------------------------


LLM_CALLS = [
    ("get", "/llm/health", None),
    ("post", "/llm/trial", {"prompt": "س"}),
    ("post", "/llm/trial/suite", None),
]


@pytest.fixture
def llm_api():
    app.dependency_overrides[get_db] = lambda: Mock(spec=Session)
    for dependency in (get_provider, get_health_provider):
        app.dependency_overrides[dependency] = lambda: MockLLMProvider(model_name="m")
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _call(client, method, path, body):
    return getattr(client, method)(path, **({"json": body} if body else {}))


@pytest.mark.parametrize(("method", "path", "body"), LLM_CALLS)
def test_llm_endpoints_need_a_login(llm_api, method, path, body) -> None:
    assert _call(llm_api, method, path, body).status_code == 401


@pytest.mark.parametrize("role", ["client", "lawyer"])
@pytest.mark.parametrize(("method", "path", "body"), LLM_CALLS)
def test_llm_endpoints_are_forbidden_to_clients_and_lawyers(
    llm_api, role, method, path, body
) -> None:
    app.dependency_overrides[get_current_user] = lambda: User(
        email="u@example.com", role=role, password_hash="h"
    )
    assert _call(llm_api, method, path, body).status_code == 403


@pytest.mark.parametrize(("method", "path", "body"), LLM_CALLS)
def test_llm_endpoints_work_for_admins(llm_api, method, path, body) -> None:
    app.dependency_overrides[get_current_user] = lambda: User(
        email="a@example.com", role="admin", password_hash="h"
    )
    assert _call(llm_api, method, path, body).status_code == 200


def test_llm_health_never_returns_the_key(net) -> None:
    app.dependency_overrides[get_current_user] = lambda: User(
        email="a@example.com", role="admin", password_hash="h"
    )
    app.dependency_overrides[get_health_provider] = lambda: _provider()
    net.outcomes = [b'{"data": []}']
    try:
        with TestClient(app) as client:
            resp = client.get("/llm/health")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json() == {
        "provider": "openai",
        "model": "gpt-test",
        "status": "healthy",
        "healthy": True,
        "fallback": None,
    }
    assert KEY not in resp.text
    assert net.requests[0].get_header("Authorization") == f"Bearer {KEY}"
    assert net.requests[0].full_url == "https://api.openai.com/v1/models/gpt-test"


@pytest.mark.parametrize(
    "configured",
    [
        {"llm_provider": "local", "llm_timeout_seconds": 120},
        {
            "llm_provider": "openai",
            "openai_api_key": KEY,
            "openai_model": "gpt-test",
            "openai_timeout_seconds": 30,
            "llm_allow_unredacted": True,
        },
    ],
)
def test_llm_health_gives_up_after_five_seconds(monkeypatch, configured) -> None:
    """Not after the chat's timeout, which the trials still use."""
    settings, timeouts = Settings(**configured), []

    def urlopen(_request, timeout):
        timeouts.append(timeout)
        raise TimeoutError

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_current_user] = lambda: User(
        email="a@example.com", role="admin", password_hash="h"
    )
    try:
        with TestClient(app) as client:
            resp = client.get("/llm/health")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert (resp.json()["status"], resp.json()["healthy"]) == ("unreachable", False)
    assert timeouts == [5.0]
    assert get_provider(settings).inner.timeout in (30, 120)


@pytest.mark.anyio
@pytest.mark.parametrize("code", [401, 404])  # a bad key, a retired model
async def test_health_check_fails_without_trying_the_bare_url(net, code) -> None:
    net.outcomes = [_http_error(code), b"{}"]
    assert await _provider().health_check() is False
    assert len(net.requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("code", [429, 500, 503])
async def test_health_check_tries_one_brief_error_again(net, monkeypatch, code) -> None:
    monkeypatch.setattr("services.llm.providers.openai.time", net)
    net.outcomes = [_http_error(code), b"{}"]
    assert await _provider().health_check() is True
    assert net.sleeps == [1.0]

    net.outcomes = [_http_error(code), _http_error(code), b"{}"]
    assert await _provider().health_check() is False
    assert len(net.requests) == 4  # two each time, never a third


@pytest.mark.anyio
@pytest.mark.parametrize("code", [None, "missing_scope"])
async def test_a_key_that_only_cannot_read_models_is_unverified(net, code) -> None:
    """It may still be allowed to chat: neither healthy nor failed."""
    net.outcomes = [_forbidden(code, NO_MODEL_READ)]
    with pytest.raises(ModelUnverifiedError, match="Models: Read") as raised:
        await _provider().health_check()
    assert KEY not in str(raised.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        ("unsupported_country_region_territory", "Country not supported"),
        ("unsupported_country_region_territory", NO_MODEL_READ),
        ("model_not_found", f"Project has no access to the model {KEY}"),
        (None, "You have insufficient permissions for this operation."),
        (None, NO_MODEL_READ.replace("api.model.read", "model.request")),
        (
            None,
            NO_MODEL_READ.replace("api.model.read", "api.model.read, model.request"),
        ),
        (None, None),
        b"",
        b"<html>blocked</html>",
        b"[]",
        b'{"error": "no"}',
        # The reason comes after the part that is read.
        json.dumps({"pad": "x" * 9000, "error": {"message": NO_MODEL_READ}}).encode(),
    ],
)
async def test_every_other_403_fails_and_its_body_is_not_logged(
    net, caplog, error
) -> None:
    net.outcomes = [
        _http_error(403, body=error) if isinstance(error, bytes) else _forbidden(*error)
    ]
    with caplog.at_level(logging.DEBUG):
        assert await _provider().health_check() is False
    assert "HTTP 403" in caplog.text
    for part in (KEY, "Country", "insufficient", "blocked"):
        assert part not in caplog.text


@pytest.mark.anyio
async def test_the_health_check_reads_only_the_start_of_an_error(net) -> None:
    body = io.BytesIO(b"x" * 100_000)
    net.outcomes = [
        urllib.error.HTTPError("https://x", 403, "err", {}, body)  # type: ignore[arg-type]
    ]
    reads = []
    original = body.read
    body.read = lambda size=-1: reads.append(size) or original(size)  # type: ignore[method-assign]
    assert await _provider().health_check() is False
    assert reads == [8192]


def test_llm_health_says_unverified_not_healthy(net) -> None:
    app.dependency_overrides[get_current_user] = lambda: User(
        email="a@example.com", role="admin", password_hash="h"
    )
    app.dependency_overrides[get_health_provider] = lambda: _provider()
    net.outcomes = [_forbidden(None, NO_MODEL_READ)]
    try:
        with TestClient(app) as client:
            resp = client.get("/llm/health")
    finally:
        app.dependency_overrides.clear()
    assert (resp.json()["status"], resp.json()["healthy"]) == ("unverified", False)


@pytest.mark.anyio
@pytest.mark.parametrize("base", ["https://proxy.test", "https://proxy.test/v1/"])
async def test_health_check_accepts_a_base_with_or_without_v1(net, base) -> None:
    net.outcomes = [b"{}"]
    await _provider(api_base=base).health_check()
    assert net.requests[0].full_url == "https://proxy.test/v1/models/gpt-test"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error", [http.client.BadStatusLine("x"), ValueError("bad URL")]
)
async def test_health_check_is_false_on_any_error(net, error) -> None:
    net.outcomes = [error]
    assert await _provider().health_check() is False


@pytest.mark.anyio
async def test_health_check_uses_the_provider_timeout(monkeypatch) -> None:
    timeouts = []

    def urlopen(_request, timeout):
        timeouts.append(timeout)
        raise OSError

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    await _provider(timeout=7).health_check()
    assert timeouts == [7]


@pytest.mark.anyio
async def test_health_check_is_false_when_the_base_is_not_a_url() -> None:
    assert await _provider(api_base="api.openai.com").health_check() is False


# --- fix-up: token limit, required model, deadline, Retry-After ----------------


def test_openai_sends_max_completion_tokens(net) -> None:
    net.outcomes = [_completion("ok"), _sse("ok")]
    params = LLMParameters(max_tokens=64)
    _provider().generate([LLMMessage.user("س")], params)
    list(_provider().stream([LLMMessage.user("س")], params))
    for i in (0, 1):
        assert net.body(i)["max_completion_tokens"] == 64
        assert "max_tokens" not in net.body(i)


def test_json_schema_is_sent_non_strict(net) -> None:
    schema = {"type": "json_schema", "json_schema": {"name": "a", "strict": True}}
    params = LLMParameters(extra={"response_format": schema})
    net.outcomes = [_completion("{}"), _completion("{}")]
    _provider().generate([LLMMessage.user("س")], params)
    assert net.body()["response_format"]["json_schema"] == {
        "name": "a",
        "strict": False,
    }
    assert schema["json_schema"]["strict"] is True  # the caller's copy is untouched
    LocalLLMProvider().generate([LLMMessage.user("س")], params)
    assert net.body(1)["response_format"]["json_schema"]["strict"] is True


def test_reasoning_effort_replaces_temperature(net) -> None:
    params = LLMParameters(temperature=0.0, top_p=0.9)
    net.outcomes = [_completion("ok"), _sse("ok"), _completion("ok")]
    reasoning = _provider(reasoning_effort="none")
    reasoning.generate([LLMMessage.user("س")], params)
    list(reasoning.stream([LLMMessage.user("س")], params))
    _provider().generate([LLMMessage.user("س")], params)
    for i in (0, 1):
        assert net.body(i)["reasoning_effort"] == "none"
        assert not {"temperature", "top_p"} & net.body(i).keys()
    assert net.body(2)["temperature"] == 0.0
    assert "reasoning_effort" not in net.body(2)


def test_model_and_reasoning_are_settings() -> None:
    defaults = {k: Settings.model_fields[k].default for k in Settings.model_fields}
    assert defaults["openai_model"] == "gpt-6-luna"  # not a retired one
    assert defaults["openai_reasoning_effort"] == "none"
    provider = get_llm_provider(
        _settings(llm_allow_unredacted=True, openai_reasoning_effort=" Low ")
    )
    assert (provider.model_name, provider.reasoning_effort) == ("gpt-test", "low")
    off = _settings(llm_allow_unredacted=True, openai_reasoning_effort="")
    assert get_llm_provider(off).reasoning_effort is None


def test_app_refuses_openai_embeddings_without_a_key(monkeypatch) -> None:
    monkeypatch.setattr(
        app_main,
        "settings",
        _settings(
            llm_provider="mock",
            embedding_provider="openai",
            openai_api_key=None,
            llm_allow_unredacted=True,
        ),
    )
    with pytest.raises(LLMConfigurationError, match="EMBEDDING_PROVIDER"):
        with TestClient(app):
            pass


def test_local_still_sends_max_tokens(net) -> None:
    net.outcomes = [_completion("ok")]
    LocalLLMProvider().generate([LLMMessage.user("س")], LLMParameters(max_tokens=64))
    assert net.body()["max_tokens"] == 64
    assert "max_completion_tokens" not in net.body()


@pytest.mark.parametrize("model", [None, "", "  "])
def test_openai_model_is_required(model) -> None:
    with pytest.raises(LLMConfigurationError, match="OPENAI_MODEL"):
        get_llm_provider(_settings(openai_model=model, llm_allow_unredacted=True))


def test_app_refuses_to_start_without_a_model(monkeypatch) -> None:
    monkeypatch.setattr(
        app_main, "settings", _settings(openai_model=None, llm_allow_unredacted=True)
    )
    with pytest.raises(LLMConfigurationError, match="OPENAI_MODEL"):
        with TestClient(app):
            pass


def test_factory_uses_the_openai_timeouts() -> None:
    provider = get_llm_provider(
        _settings(
            llm_allow_unredacted=True,
            llm_timeout_seconds=120,
            openai_timeout_seconds=20,
            openai_total_deadline_seconds=45,
        )
    )
    assert (provider.timeout, provider.total_deadline) == (20, 45)
    defaults = get_llm_provider(_settings(llm_allow_unredacted=True))
    assert (defaults.timeout, defaults.total_deadline) == (30, 60)


def test_deadline_stops_further_attempts(net) -> None:
    # Slow 503s: 25 s each. After two, a third (wait 1 s + 30 s) can't finish.
    net.outcomes = [(25, _http_error(503))] * 3
    with pytest.raises(ProviderTimeoutError, match="no time left"):
        _provider().generate([LLMMessage.user("س")])
    assert len(net.requests) == 2
    assert net.now == 50.5  # 25 + 0.5 + 25; nothing waited after the deadline check


def test_retry_after_seconds_is_honoured(net) -> None:
    net.outcomes = [_http_error(429, "2"), _http_error(503, "3"), _completion("ok")]
    assert _provider().generate([LLMMessage.user("س")]).content == "ok"
    assert net.sleeps == [2.0, 3.0]


def test_retry_after_http_date_is_honoured(net) -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=6), usegmt=True)
    net.outcomes = [_http_error(429, when), _completion("ok")]
    _provider().generate([LLMMessage.user("س")])
    assert 4 <= net.sleeps[0] <= 6


def test_retry_after_is_capped_by_the_deadline(net) -> None:
    # At t=10, waiting 20 s still leaves a full 30 s attempt: wait, then retry.
    net.outcomes = [(10, _http_error(429, "20")), _completion("ok")]
    _provider().generate([LLMMessage.user("س")])
    assert net.sleeps == [20.0] and net.now == 30
    # At t=10, waiting 25 s would leave only 25 s: fail now, don't wait.
    net.outcomes, net.sleeps, net.now = [(10, _http_error(429, "25"))], [], 0.0
    with pytest.raises(ProviderRateLimitedError):
        _provider().generate([LLMMessage.user("س")])
    assert net.sleeps == [] and net.now == 10


@pytest.mark.parametrize("code", [429, 503])
def test_retry_after_past_the_deadline_fails_at_once(net, code) -> None:
    net.outcomes = [_http_error(code, "120"), _completion("never")]
    with pytest.raises(ProviderRateLimitedError) as caught:
        _provider().generate([LLMMessage.user("س")])
    assert caught.value.code == "rate_limited"
    assert len(net.requests) == 1 and net.sleeps == [] and net.now == 0


# --- worst-case wall time (defaults: 30 s per attempt, 60 s per call) ----------

WORST_PROVIDER_SCRIPTS = {
    "timeouts": [TimeoutError("t")] * 3,
    "slow 5xx": [(19.5, _http_error(502))] * 3,
    "429 without Retry-After": [(29, _http_error(429))] * 3,
    "slow 5xx then slow success": [(29, _http_error(500)), (29, _completion("ok"))],
}


@pytest.mark.parametrize(
    "script", WORST_PROVIDER_SCRIPTS.values(), ids=list(WORST_PROVIDER_SCRIPTS)
)
def test_one_provider_call_never_passes_the_deadline(net, script) -> None:
    net.outcomes = list(script)
    try:
        _provider().generate([LLMMessage.user("س")])
    except (ProviderTimeoutError, ProviderRateLimitedError, LLMProviderError):
        pass
    assert net.now <= 60


@pytest.fixture
def fake_async_sleep(net, monkeypatch):
    async def sleep(seconds: float) -> None:
        net.now += seconds

    monkeypatch.setattr("services.llm.structured.asyncio.sleep", sleep)


@pytest.mark.anyio
async def test_structured_does_not_retry_timeouts_or_rate_limits(
    net, fake_async_sleep
) -> None:
    from services.intake.agent import AgentProposal

    net.outcomes = [TimeoutError("t")]
    result = await generate_structured(_provider(), MESSAGES, AgentProposal)
    assert result.failure == FailureKind.TIMEOUT and result.attempts == 1
    assert net.now == 30  # was 30 + 0.5 + 30 (+ the provider's own retries)

    net.outcomes, net.now = [_http_error(429, "120")], 0.0
    result = await generate_structured(_provider(), MESSAGES, AgentProposal)
    assert result.attempts == 1 and net.now == 0


@pytest.mark.anyio
async def test_structured_worst_case_is_three_provider_calls(
    net, fake_async_sleep
) -> None:
    """The worst one structured call can do with the defaults: 180.5 s.

    Slow 5xx until the provider gives up (60 s), the structured retry (0.5 s),
    a slow invalid answer (60 s), then a slow repair (60 s).
    """
    from services.intake.agent import AgentProposal

    # Each provider call uses its whole 60 s: 14.25 + 0.5 + 14.25 + 1 + 30.
    slow_5xx = [(14.25, _http_error(502))] * 2 + [(30, _http_error(502))]
    # 29.5 + 0.5 + 30: a 500, then a slow answer the schema rejects.
    slow_bad = [(29.5, _http_error(500)), (30, _completion("not json"))]
    slow_repair = [(29.5, _http_error(500)), (30, _completion("still not json"))]
    net.outcomes = slow_5xx + slow_bad + slow_repair

    result = await generate_structured(_provider(), MESSAGES, AgentProposal)

    assert result.attempts == 3 and not result.ok
    assert net.now == 3 * 60 + 0.5
