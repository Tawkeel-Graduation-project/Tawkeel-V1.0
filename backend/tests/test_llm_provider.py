"""Unit tests for the LLM provider abstraction, interface, and configuration."""

import io
import json
import urllib.error

import pytest
from pydantic import ValidationError
from services.llm import (
    BaseLLMProvider,
    InvalidPromptError,
    LLMConfigurationError,
    LLMMessage,
    LLMParameters,
    LLMProviderError,
    LLMResponse,
    LLMStreamChunk,
    LocalLLMProvider,
    MessageRole,
    MockLLMProvider,
    ProviderUnavailableError,
    get_llm_provider,
    list_available_providers,
    register_provider,
)
from services.llm.usage import FREE

from app.core.config import Settings


def _make_valid_settings(**kwargs) -> Settings:
    """Create a minimal valid Settings instance for LLM testing."""
    defaults = {
        "database_url": "postgresql://test:test@localhost:5432/test",
        "jwt_secret_key": "abcdefgh" * 4,
    }
    defaults.update(kwargs)
    return Settings(**defaults)


# --- Models & Schema Tests ----------------------------------------------------


def test_llm_message_constructors_and_immutability() -> None:
    sys_msg = LLMMessage.system("أنت مساعد قانوني مصري.")
    assert sys_msg.role == MessageRole.SYSTEM
    assert sys_msg.content == "أنت مساعد قانوني مصري."

    user_msg = LLMMessage.user("ما هي مهلة الإخطار؟", name="ahmed")
    assert user_msg.role == MessageRole.USER
    assert user_msg.content == "ما هي مهلة الإخطار؟"
    assert user_msg.name == "ahmed"

    asst_msg = LLMMessage.assistant("شهران طبقاً للمادة 111.")
    assert asst_msg.role == MessageRole.ASSISTANT
    assert asst_msg.content == "شهران طبقاً للمادة 111."

    with pytest.raises(ValidationError):
        sys_msg.content = "mutated"  # type: ignore[misc]


def test_llm_parameters_validation() -> None:
    params = LLMParameters(temperature=0.7, max_tokens=1024, stop=["\n\n"])
    assert params.temperature == 0.7
    assert params.max_tokens == 1024
    assert params.stop == ["\n\n"]

    with pytest.raises(ValidationError):
        LLMParameters(temperature=2.5)  # Max is 2.0

    with pytest.raises(ValidationError):
        LLMParameters(temperature=-0.1)  # Min is 0.0

    with pytest.raises(ValidationError):
        LLMParameters(max_tokens=0)  # Must be >= 1


def test_llm_stream_chunk_structure() -> None:
    chunk = LLMStreamChunk(delta="مرحباً")
    assert chunk.delta == "مرحباً"
    assert not chunk.is_complete
    assert chunk.finish_reason is None

    final_chunk = LLMStreamChunk(delta="", is_complete=True, finish_reason="stop")
    assert final_chunk.is_complete
    assert final_chunk.finish_reason == "stop"


# --- Provider Interface & Validation Tests ------------------------------------


def test_validate_messages_rejects_empty_list() -> None:
    with pytest.raises(InvalidPromptError, match="cannot be empty"):
        BaseLLMProvider.validate_messages([])


def test_validate_messages_rejects_invalid_types() -> None:
    with pytest.raises(InvalidPromptError, match="instance of LLMMessage"):
        BaseLLMProvider.validate_messages(["not a message"])  # type: ignore[arg-type]


# --- Mock Provider Tests ------------------------------------------------------


def test_mock_provider_synchronous_generate() -> None:
    provider = MockLLMProvider(
        model_name="mock-qwen-7b",
        canned_responses={"عقد": "العقد شريعة المتعاقدين."},
    )
    assert provider.name == "mock"
    assert provider.model_name == "mock-qwen-7b"

    messages = [
        LLMMessage.system("تعليمات"),
        LLMMessage.user("سؤال عن عقد العمل"),
    ]
    response = provider.generate(messages)

    assert isinstance(response, LLMResponse)
    assert response.content == "العقد شريعة المتعاقدين."
    assert response.model == "mock-qwen-7b"
    assert response.provider == "mock"
    assert response.usage.prompt_tokens > 0
    assert response.usage.completion_tokens > 0
    expected_tokens = response.usage.prompt_tokens + response.usage.completion_tokens
    assert response.usage.total_tokens == expected_tokens
    assert len(provider.recorded_calls) == 1


@pytest.mark.anyio
async def test_mock_provider_async_generate() -> None:
    provider = MockLLMProvider()
    messages = [LLMMessage.user("سؤال تجريبي")]
    response = await provider.agenerate(messages)

    assert isinstance(response, LLMResponse)
    assert response.content == provider.default_response


def test_mock_provider_synchronous_streaming() -> None:
    provider = MockLLMProvider(default_response="كلمة أولى ثانية ثالثة")
    messages = [LLMMessage.user("سؤال")]

    chunks = list(provider.stream(messages))
    assert len(chunks) > 1

    content = "".join(c.delta for c in chunks)
    assert content == "كلمة أولى ثانية ثالثة"

    final_chunk = chunks[-1]
    assert final_chunk.is_complete
    assert final_chunk.finish_reason == "stop"
    assert final_chunk.usage is not None
    assert final_chunk.usage.total_tokens > 0


@pytest.mark.anyio
async def test_mock_provider_async_streaming() -> None:
    provider = MockLLMProvider(default_response="أ ب ج")
    messages = [LLMMessage.user("سؤال")]

    chunks = []
    async for chunk in provider.astream(messages):
        chunks.append(chunk)

    assert len(chunks) > 1
    assert "".join(c.delta for c in chunks) == "أ ب ج"
    assert chunks[-1].is_complete


@pytest.mark.anyio
async def test_mock_provider_failure_mode() -> None:
    provider = MockLLMProvider(should_fail=True)
    messages = [LLMMessage.user("سؤال")]

    with pytest.raises(LLMProviderError, match="Simulated mock provider failure"):
        provider.generate(messages)

    with pytest.raises(LLMProviderError):
        await provider.agenerate(messages)


@pytest.mark.anyio
async def test_mock_provider_health_check() -> None:
    healthy_provider = MockLLMProvider(healthy=True)
    assert await healthy_provider.health_check() is True

    unhealthy_provider = MockLLMProvider(healthy=False)
    assert await unhealthy_provider.health_check() is False


# --- Factory & Configuration Tests --------------------------------------------


def test_list_available_providers() -> None:
    providers = list_available_providers()
    assert "mock" in providers


def test_get_llm_provider_default_mock() -> None:
    settings = _make_valid_settings(llm_provider="mock", llm_model="custom-legal-model")
    provider = get_llm_provider(settings)

    assert isinstance(provider, BaseLLMProvider)
    assert provider.name == "mock"
    assert provider.model_name == "custom-legal-model"


def test_get_llm_provider_unsupported_raises_configuration_error() -> None:
    settings = _make_valid_settings(llm_provider="nonexistent-vendor")
    with pytest.raises(LLMConfigurationError) as exc:
        get_llm_provider(settings)

    assert "Unsupported or unregistered LLM provider" in str(exc.value)
    assert "nonexistent-vendor" in str(exc.value)


def test_register_custom_provider_dynamically(usage_meter) -> None:
    class DummyCustomProvider(BaseLLMProvider):
        @property
        def name(self) -> str:
            return "custom-test"

        @property
        def model_name(self) -> str:
            return "dummy-model"

        def generate(self, messages, parameters=None):
            return LLMResponse(
                content="dummy", model="dummy-model", provider="custom-test"
            )

        async def agenerate(self, messages, parameters=None):
            return self.generate(messages, parameters)

        def stream(self, messages, parameters=None):
            yield LLMStreamChunk(delta="dummy", is_complete=True)

        async def astream(self, messages, parameters=None):
            yield LLMStreamChunk(delta="dummy", is_complete=True)

        async def health_check(self) -> bool:
            return True

    register_provider("custom-test", lambda cfg: DummyCustomProvider())

    assert "custom-test" in list_available_providers()

    settings = _make_valid_settings(llm_provider="custom-test")
    provider = get_llm_provider(settings)
    assert provider.name == "custom-test"
    # SCRUM-484: a provider not run locally needs a price before any call.
    with pytest.raises(LLMConfigurationError, match="No price"):
        provider.generate([LLMMessage.user("test")])
    usage_meter.prices["dummy-model"] = FREE
    assert provider.generate([LLMMessage.user("test")]).content == "dummy"


def test_settings_llm_fields_validation() -> None:
    settings = _make_valid_settings(
        llm_provider="  OLLAMA  ",
        llm_model="qwen2.5:7b",
        llm_api_base="http://localhost:11434",
        llm_temperature=0.1,
        llm_timeout_seconds=45.0,
    )
    assert settings.llm_provider == "ollama"  # Stripped and lowercased
    assert settings.llm_model == "qwen2.5:7b"
    assert settings.llm_api_base == "http://localhost:11434"
    assert settings.llm_temperature == 0.1
    assert settings.llm_timeout_seconds == 45.0

    with pytest.raises(ValidationError):
        _make_valid_settings(llm_provider="")

    with pytest.raises(ValidationError):
        _make_valid_settings(llm_model="   ")

    with pytest.raises(ValidationError):
        _make_valid_settings(llm_temperature=2.1)


def test_app_llm_router_export() -> None:
    """Ensure app.llm exposes the FastAPI router."""
    from fastapi import APIRouter

    import app.llm as app_llm

    assert isinstance(app_llm.router, APIRouter)


def test_get_llm_provider_ollama_and_local() -> None:
    settings_ollama = _make_valid_settings(
        llm_provider="ollama",
        llm_model="qwen2.5:7b",
        llm_api_base="http://localhost:11434",
    )
    provider_ollama = get_llm_provider(settings_ollama)
    assert isinstance(provider_ollama.inner, LocalLLMProvider)  # metered
    assert provider_ollama.name == "ollama"
    assert provider_ollama.model_name == "qwen2.5:7b"
    assert provider_ollama.api_base == "http://localhost:11434"

    settings_local = _make_valid_settings(
        llm_provider="local",
        llm_model="llama3.2:3b",
        llm_api_base="http://localhost:8000/v1",
    )
    provider_local = get_llm_provider(settings_local)
    assert isinstance(provider_local.inner, LocalLLMProvider)
    assert provider_local.name == "local"
    assert provider_local.model_name == "llama3.2:3b"
    assert provider_local.api_base == "http://localhost:8000/v1"


def test_local_provider_offline_handling() -> None:
    # Port 59999 should not have a daemon running
    provider = LocalLLMProvider(
        model_name="test-model",
        api_base="http://localhost:59999",
        timeout=1.0,
    )
    with pytest.raises(ProviderUnavailableError) as exc_info:
        provider.generate([LLMMessage.user("مرحبا")])
    assert "Could not connect to local LLM provider" in str(exc_info.value)


@pytest.mark.anyio
async def test_local_provider_health_check_offline() -> None:
    provider = LocalLLMProvider(
        model_name="test-model",
        api_base="http://localhost:59999",
        timeout=0.5,
    )
    healthy = await provider.health_check()
    assert healthy is False


def test_provider_maps_message_refusal_to_provider_refusal_error(monkeypatch) -> None:
    """PR #560 Thread #7: OpenAI message.refusal raises ProviderRefusalError."""
    import io
    import json

    from services.llm import outbound
    from services.llm.exceptions import ProviderRefusalError
    from services.llm.providers.openai import OpenAIProvider

    class _PassCall:
        def __init__(self, messages):
            self.messages = list(messages)

        def restore(self, text: str) -> str:
            return text

        def restore_stream(self, deltas):
            yield from deltas

    class _FakeResp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()
            return False

    body = json.dumps(
        {
            "model": "gpt-6-luna",
            "choices": [
                {
                    "message": {"content": None, "refusal": "RAW_REFUSAL_SECRET"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5},
        }
    ).encode("utf-8")

    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_kw: _FakeResp(body))
    local = LocalLLMProvider(model_name="test-model", api_base="http://localhost:11434")
    with pytest.raises(ProviderRefusalError) as exc_info:
        local.generate([LLMMessage.user("hello")])
    assert "RAW_REFUSAL_SECRET" not in str(exc_info.value)
    assert "RAW_REFUSAL_SECRET" not in exc_info.value.message_ar
    assert exc_info.value.retryable is False

    prior = outbound.get_outbound_filter()
    fake_filter = type("_Pass", (), {"prepare": lambda _s, msgs: _PassCall(msgs)})()
    outbound.register_outbound_filter(fake_filter)  # type: ignore[arg-type]
    try:
        oai = OpenAIProvider(model_name="gpt-6-luna", api_key="sk-test-fake")
        with pytest.raises(ProviderRefusalError):
            oai.generate([LLMMessage.user("hello")])

        null_body = json.dumps(
            {
                "model": "gpt-6-luna",
                "choices": [{"message": {"content": None}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 0,
                    "total_tokens": 5,
                },
            }
        ).encode("utf-8")
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda *_a, **_kw: _FakeResp(null_body)
        )
        res = oai.generate([LLMMessage.user("hello")])
        assert res.content == ""
    finally:
        outbound.register_outbound_filter(prior)


def test_provider_refusal_metering_whitespace_structured_and_presenter(
    monkeypatch,
) -> None:
    """Round 5: billed refusals keep usage/estimate, whitespace content still
    raises, structured classifies PROVIDER_REFUSAL without retry, and presenter
    maps it to ANSWER_FAILED."""
    import asyncio
    import io
    import json
    from unittest.mock import MagicMock

    from pydantic import BaseModel
    from services.llm import usage as llm_usage
    from services.llm.exceptions import ProviderRefusalError
    from services.llm.structured import FailureKind, generate_structured
    from services.llm.usage import MeteredProvider
    from services.rag.chain import AnswerFailure, AnswerOutcome
    from services.rag.presenter import ReplyKind, present_outcome

    class _FakeResp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()
            return False

    # Whitespace-only content with refusal must still raise ProviderRefusalError
    # and attach the reported usage.
    ws_body = json.dumps(
        {
            "model": "gpt-6-luna",
            "choices": [
                {
                    "message": {"content": "   ", "refusal": "declined"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        }
    ).encode("utf-8")
    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_kw: _FakeResp(ws_body))
    local = LocalLLMProvider(model_name="test-model", api_base="http://localhost:11434")
    with pytest.raises(ProviderRefusalError) as exc_info:
        local.generate([LLMMessage.user("hello")])
    assert exc_info.value.usage is not None
    assert exc_info.value.usage.prompt_tokens == 12
    assert exc_info.value.usage.total_tokens == 15

    # MeteredProvider records reported usage when present.
    meter = MagicMock()
    ctx = llm_usage.UsageContext(purpose=llm_usage.EVAL)
    metered = MeteredProvider(local, ctx)
    prior_meter = llm_usage._meter
    llm_usage.configure_meter(meter)
    try:
        with pytest.raises(ProviderRefusalError):
            metered.generate([LLMMessage.user("hello")])
        assert meter.record.call_count == 1
        rec_args, rec_kwargs = meter.record.call_args
        assert rec_args[3] is not None
        assert rec_args[3].prompt_tokens == 12
        assert rec_args[3].total_tokens == 15
        assert rec_kwargs["outcome"] == "error"

        # When usage is missing from the refusal payload, MeteredProvider falls back
        # to prompt token estimation so billed prompt tokens are not recorded as 0.
        no_usage_body = json.dumps(
            {
                "model": "gpt-6-luna",
                "choices": [
                    {
                        "message": {"content": "", "refusal": "declined"},
                        "finish_reason": "stop",
                    }
                ],
            }
        ).encode("utf-8")
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda *_a, **_kw: _FakeResp(no_usage_body)
        )
        meter.reset_mock()
        with pytest.raises(ProviderRefusalError):
            metered.generate([LLMMessage.user("some prompt text")])
        assert meter.record.call_count == 1
        _, rec_kwargs2 = meter.record.call_args
        assert rec_kwargs2["estimated_prompt"] > 0
        assert rec_kwargs2["outcome"] == "error"
    finally:
        llm_usage.configure_meter(prior_meter)

    # generate_structured maps ProviderRefusalError -> PROVIDER_REFUSAL (1 try).
    class _Dummy(BaseModel):
        answer: str

    calls = {"n": 0}

    class _RefuseProvider(LocalLLMProvider):
        def generate(self, messages, parameters=None):  # noqa: ARG002
            calls["n"] += 1
            raise ProviderRefusalError("refused")

        async def agenerate(self, messages, parameters=None):  # noqa: ARG002
            calls["n"] += 1
            raise ProviderRefusalError("refused")

    sr = asyncio.run(
        generate_structured(
            _RefuseProvider(model_name="m", api_base="http://localhost:11434"),
            [LLMMessage.user("hi")],
            _Dummy,
        )
    )
    assert sr.ok is False
    assert sr.failure == FailureKind.PROVIDER_REFUSAL
    assert calls["n"] == 1

    # present_outcome maps AnswerFailure.PROVIDER_REFUSAL -> ANSWER_FAILED.
    outcome = AnswerOutcome.failed(AnswerFailure.PROVIDER_REFUSAL)
    reply = present_outcome(outcome)
    assert reply.kind == ReplyKind.ANSWER_FAILED


@pytest.mark.parametrize(
    "error_code",
    ["invalid_prompt", "content_filter", "content_policy_violation"],
)
def test_openai_http_400_policy_rejection_maps_to_refusal_without_echo(
    monkeypatch, error_code: str
) -> None:
    """PR #560 Thread #46: policy 400 codes map to ProviderRefusalError safely."""
    import io
    import json
    import urllib.error

    from services.llm.exceptions import ProviderRefusalError
    from services.llm.outbound import get_outbound_filter, register_outbound_filter
    from services.llm.providers.openai import OpenAIProvider

    class _PassCall:
        def __init__(self, messages):
            self.messages = list(messages)

        def restore(self, text: str) -> str:
            return text

        def restore_stream(self, deltas):
            yield from deltas

    class _PassthroughFilter:
        def prepare(self, messages):
            return _PassCall(messages)

    prev = get_outbound_filter()
    register_outbound_filter(_PassthroughFilter())  # type: ignore[arg-type]
    try:
        payload = json.dumps(
            {
                "error": {
                    "code": error_code,
                    "message": "CANARY_SECRET_PROMPT_ECHO",
                }
            }
        ).encode("utf-8")

        def _raise_400(req, timeout=None):  # noqa: ARG001
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {}, io.BytesIO(payload)
            )

        monkeypatch.setattr("urllib.request.urlopen", _raise_400)
        provider = OpenAIProvider(model_name="gpt-6-luna", api_key="sk-test-123")
        with pytest.raises(ProviderRefusalError) as exc_info:
            provider.generate([LLMMessage.user("hi")])
        assert exc_info.value.billable is False
        assert exc_info.value.usage is None
        assert error_code in str(exc_info.value)
        assert "CANARY_SECRET_PROMPT_ECHO" not in str(exc_info.value)
    finally:
        register_outbound_filter(prev)


@pytest.mark.parametrize(
    "raw_body",
    [
        b'{"error": {"code": "invalid_value", "message": "CANARY_SECRET"}}',
        b"not json at all CANARY_SECRET",
        b"[" * 4096 + b"]" * 4096,
    ],
)
def test_openai_http_400_non_policy_still_maps_to_invalid_prompt(
    monkeypatch, raw_body: bytes
) -> None:
    """Generic HTTP 400s remain InvalidPromptError without leaking body."""
    import io
    import urllib.error

    from services.llm.outbound import get_outbound_filter, register_outbound_filter
    from services.llm.providers.openai import OpenAIProvider

    class _PassCall:
        def __init__(self, messages):
            self.messages = list(messages)

        def restore(self, text: str) -> str:
            return text

        def restore_stream(self, deltas):
            yield from deltas

    class _PassthroughFilter:
        def prepare(self, messages):
            return _PassCall(messages)

    prev = get_outbound_filter()
    register_outbound_filter(_PassthroughFilter())  # type: ignore[arg-type]
    try:

        def _raise_400(req, timeout=None):  # noqa: ARG001
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {}, io.BytesIO(raw_body)
            )

        monkeypatch.setattr("urllib.request.urlopen", _raise_400)
        provider = OpenAIProvider(model_name="gpt-6-luna", api_key="sk-test-123")
        with pytest.raises(InvalidPromptError) as exc_info:
            provider.generate([LLMMessage.user("hi")])
        assert "CANARY_SECRET" not in str(exc_info.value)
    finally:
        register_outbound_filter(prev)


def test_local_provider_http_400_invalid_prompt_and_read_oserror(monkeypatch) -> None:
    """Non-OpenAI servers keep HTTP 400 invalid_prompt as InvalidPromptError,
    and an OSError reading the error body falls back cleanly."""
    import io
    import urllib.error

    from services.llm.outbound import get_outbound_filter, register_outbound_filter
    from services.llm.providers.openai import OpenAIProvider

    body = b'{"error": {"code": "invalid_prompt", "message": "bad schema"}}'

    def _raise_400(req, timeout=None):  # noqa: ARG001
        raise urllib.error.HTTPError(
            req.full_url, 400, "Bad Request", {}, io.BytesIO(body)
        )

    monkeypatch.setattr("urllib.request.urlopen", _raise_400)
    local = LocalLLMProvider(model_name="test-model", api_base="http://localhost:11434")
    with pytest.raises(InvalidPromptError):
        local.generate([LLMMessage.user("hi")])

    class _BrokenBody(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:  # noqa: ARG002
            raise OSError("broken stream")

    class _PassCall:
        def __init__(self, messages):
            self.messages = list(messages)

        def restore(self, text: str) -> str:
            return text

        def restore_stream(self, deltas):
            yield from deltas

    prev = get_outbound_filter()
    fake = type("_Pass", (), {"prepare": lambda _s, m: _PassCall(m)})()
    register_outbound_filter(fake)  # type: ignore[arg-type]
    try:
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda req, timeout=None: (_ for _ in ()).throw(
                urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {}, _BrokenBody()
                )
            ),
        )
        oai = OpenAIProvider(model_name="gpt-6-luna", api_key="sk-test-123")
        with pytest.raises(InvalidPromptError):
            oai.generate([LLMMessage.user("hi")])
    finally:
        register_outbound_filter(prev)


def test_openai_stream_refusal_raises_provider_refusal_error(monkeypatch) -> None:
    """PR #560 #61: streamed delta.refusal raises ProviderRefusalError with usage."""
    import io
    import json

    from services.llm.exceptions import ProviderRefusalError
    from services.llm.outbound import get_outbound_filter, register_outbound_filter
    from services.llm.providers.openai import OpenAIProvider

    class _PassCall:
        def __init__(self, messages):
            self.messages = list(messages)

        def restore(self, text: str) -> str:
            return text

        def restore_stream(self, deltas):
            yield from deltas

    class _FakeSSE(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def _sse(events: list[dict]) -> _FakeSSE:
        lines = [f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in events]
        lines.append(b"data: [DONE]\n\n")
        return _FakeSSE(b"".join(lines))

    prev = get_outbound_filter()
    fake = type("_Pass", (), {"prepare": lambda _s, m: _PassCall(m)})()
    register_outbound_filter(fake)  # type: ignore[arg-type]
    try:
        oai = OpenAIProvider(model_name="gpt-6-luna", api_key="sk-test-123")

        # Pure refusal stream with trailing usage chunk.
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda req, timeout=None: _sse(
                [
                    {"choices": [{"delta": {"content": " "}}]},
                    {"choices": [{"delta": {"refusal": "I cannot "}}]},
                    {
                        "choices": [
                            {"delta": {"refusal": "comply."}, "finish_reason": "stop"}
                        ]
                    },
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 12,
                            "completion_tokens": 4,
                            "total_tokens": 16,
                        },
                    },
                ]
            ),
        )
        with pytest.raises(ProviderRefusalError) as exc_info:
            list(oai.stream([LLMMessage.user("hi")]))
        assert exc_info.value.billable is True
        assert exc_info.value.usage is not None
        assert (
            exc_info.value.usage.prompt_tokens,
            exc_info.value.usage.completion_tokens,
            exc_info.value.usage.total_tokens,
        ) == (12, 4, 16)

        # Refusal without usage chunk sets usage=None.
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda req, timeout=None: _sse(
                [{"choices": [{"delta": {"refusal": "nope"}, "finish_reason": "stop"}]}]
            ),
        )
        with pytest.raises(ProviderRefusalError) as exc_no_usage:
            list(oai.stream([LLMMessage.user("hi")]))
        assert exc_no_usage.value.usage is None

        # Non-empty content alongside refusal completes normally.
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda req, timeout=None: _sse(
                [
                    {"choices": [{"delta": {"content": "Safe answer"}}]},
                    {
                        "choices": [
                            {"delta": {"refusal": "ignored"}, "finish_reason": "stop"}
                        ]
                    },
                ]
            ),
        )
        chunks = list(oai.stream([LLMMessage.user("hi")]))
        assert "".join(c.delta for c in chunks) == "Safe answer"
        assert chunks[-1].is_complete is True
    finally:
        register_outbound_filter(prev)


@pytest.mark.anyio
async def test_stream_answer_maps_openai_streamed_refusal_to_provider_refusal(
    monkeypatch,
) -> None:
    """PR #560 #61 e2e: live chat stream_answer surfaces PROVIDER_REFUSAL."""
    import io
    import json
    from uuid import uuid4

    from services.llm.outbound import get_outbound_filter, register_outbound_filter
    from services.llm.providers.openai import OpenAIProvider
    from services.rag.chain import AnswerFailure
    from services.rag.fast import stream_answer

    class _PassCall:
        def __init__(self, messages):
            self.messages = list(messages)

        def restore(self, text: str) -> str:
            return text

        def restore_stream(self, deltas):
            yield from deltas

    class _FakeSSE(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    usage_evt = {
        "choices": [],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
    }
    sse_payload = (
        b'data: {"choices":[{"delta":{"refusal":"Cannot assist."}}]}\n\n'
        + f"data: {json.dumps(usage_evt)}\n\n".encode()
        + b"data: [DONE]\n\n"
    )
    chunk = type(
        "_Chunk",
        (),
        {
            "id": uuid4(),
            "source_name": "قانون العمل ١٤ لسنة ٢٠٢٥",
            "article_number": "111",
            "text": "نص المادة ١١١.",
            "source_type": "law",
            "source_date": None,
            "url": None,
        },
    )()

    prev = get_outbound_filter()
    fake = type("_Pass", (), {"prepare": lambda _s, m: _PassCall(m)})()
    register_outbound_filter(fake)  # type: ignore[arg-type]
    urlopen_calls = {"count": 0}

    def _fake_urlopen(req, timeout=None):  # noqa: ARG001
        urlopen_calls["count"] += 1
        return _FakeSSE(sse_payload)

    try:
        monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
        oai = OpenAIProvider(model_name="gpt-6-luna", api_key="sk-test-123")
        outcome = await stream_answer("ما هي مدة الإخطار؟", [chunk], provider=oai)
        assert urlopen_calls["count"] == 1
        assert outcome.ok is False
        assert outcome.failure == AnswerFailure.PROVIDER_REFUSAL
    finally:
        register_outbound_filter(prev)


@pytest.mark.anyio
async def test_local_provider_health_check_sends_the_key_and_fails_on_401(
    monkeypatch,
) -> None:
    sent = []

    def urlopen(request, timeout):
        sent.append(request.get_header("Authorization"))
        raise urllib.error.HTTPError(
            request.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}")
        )

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    provider = LocalLLMProvider(
        model_name="m", api_base="http://h:11434", api_key="test-key"
    )
    assert await provider.health_check() is False
    assert sent == ["Bearer test-key"]


@pytest.mark.anyio
async def test_local_provider_health_check_reads_a_limited_answer(monkeypatch) -> None:
    padded = _models("m")[:-1] + b" " * 1_000_000 + b"}"
    answers = [_models("m"), padded]
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda _request, timeout: io.BytesIO(answers.pop(0))
    )
    provider = LocalLLMProvider(model_name="m", api_base="http://h:11434")
    assert await provider.health_check() is True
    assert await provider.health_check() is False


def _models(*ids: str) -> bytes:
    return json.dumps({"object": "list", "data": [{"id": i} for i in ids]}).encode()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("model", "answer", "healthy"),
    [
        ("qwen2.5:7b", _models("qwen2.5:3b", "qwen2.5:7b"), True),
        ("qwen2.5", _models("qwen2.5:latest"), True),
        ("qwen2.5:7b", _models("qwen2.5:3b"), False),
        ("qwen2.5", _models("qwen2.5:7b"), False),
        ("qwen2.5:7b", _models(), False),
        ("qwen2.5:7b", b'{"object": "list", "data": null}', False),
        ("qwen2.5:7b", b"Ollama is running", False),
        ("qwen2.5:7b", OSError("404"), False),
    ],
)
async def test_local_provider_health_needs_the_configured_model(
    monkeypatch, model, answer, healthy
) -> None:
    """One request to /v1/models; the bare URL answering is not enough."""
    calls = []

    def urlopen(request, timeout):
        calls.append((request.full_url, timeout))
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    provider = LocalLLMProvider(
        model_name=model, api_base="http://h:11434/v1", timeout=7
    )
    assert await provider.health_check() is healthy
    assert calls == [("http://h:11434/v1/models", 7)]  # the provider's own timeout


def test_local_provider_zwc_only_content_with_refusal_raises(monkeypatch) -> None:
    """PR #560 Goldfish Gate: zero-width-only content does not mask refusal."""
    from services.llm.exceptions import ProviderRefusalError

    provider = LocalLLMProvider(model_name="m", api_base="http://h:11434/v1")

    class _Resp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self) -> bytes:
            return self._body

        def __iter__(self):
            return iter(self._body.splitlines(keepends=True))

    gen_body = json.dumps(
        {
            "model": "m",
            "choices": [
                {
                    "message": {"content": "\u200b", "refusal": "cannot comply"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
    ).encode("utf-8")
    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_kw: _Resp(gen_body))
    with pytest.raises(ProviderRefusalError):
        provider.generate([LLMMessage.user("hi")])

    stream_body = (
        b'data: {"choices":[{"delta":{"content":"\\u200b","refusal":"nope"}}]}\n\n'
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_kw: _Resp(stream_body))
    with pytest.raises(ProviderRefusalError):
        list(provider.stream([LLMMessage.user("hi")]))
