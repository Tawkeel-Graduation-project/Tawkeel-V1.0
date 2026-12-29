"""SCRUM-486: the prompt evaluation can run on OpenAI.

No network: these check the recording, the token estimate and the guards.
"""

from __future__ import annotations

import argparse
import asyncio
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from services.llm.exceptions import (
    InvalidPromptError,
    LLMConfigurationError,
    ProviderAuthError,
    ProviderRateLimitedError,
    ProviderTimeoutError,
)
from services.llm.factory import _build_openai_provider
from services.llm.models import LLMResponse, TokenUsage
from services.llm.outbound import get_outbound_filter, register_outbound_filter

from scripts import rag_prompt_eval as eval_script


class _FakeBase:
    def __init__(self, usages: list[TokenUsage]) -> None:
        self._usages = list(usages)

    def generate(self, messages, parameters=None) -> LLMResponse:
        return LLMResponse(
            content="{}", model="m", provider="p", usage=self._usages.pop(0)
        )


class _FakeRecording(eval_script._Recording, _FakeBase):
    def __init__(self, usages: list[TokenUsage]) -> None:
        super().__init__(usages)
        self._start_recording()


def test_recording_keeps_outputs_and_adds_up_tokens() -> None:
    provider = _FakeRecording(
        [
            TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120),
            TokenUsage(prompt_tokens=110, completion_tokens=30, total_tokens=140),
        ]
    )
    provider.generate([])
    provider.generate([])
    assert provider.outputs == ["{}", "{}"]
    assert provider.tokens == {"input": 210, "output": 50}
    provider._start_recording()
    assert provider.outputs == [] and provider.tokens == {"input": 0, "output": 0}


def _settings(key: str | None = "sk-test") -> SimpleNamespace:
    """The OpenAI part of the app's settings, with the app's defaults."""
    return SimpleNamespace(
        openai_api_key=SecretStr(key) if key else None,
        openai_model="gpt-test",
        openai_api_base="https://api.openai.com",
        openai_timeout_seconds=30.0,
        openai_total_deadline_seconds=60.0,
        openai_reasoning_effort="none",
        llm_max_attempts=3,
        llm_retry_backoff_seconds=0.5,
        llm_allow_unredacted=False,
    )


def _args(**overrides) -> argparse.Namespace:
    values = {"model": None, "api_base": None, "timeout": None, "provider": "openai"}
    return argparse.Namespace(**(values | overrides))


@pytest.fixture
def no_filter_after():
    prior = get_outbound_filter()
    try:
        yield
    finally:
        register_outbound_filter(prior)  # restore app filter for later tests


def test_openai_run_needs_a_key(no_filter_after) -> None:
    with pytest.raises(LLMConfigurationError, match="OPENAI_API_KEY"):
        eval_script.openai_provider(_args(), _settings(key=None))


ATTRIBUTES = (
    "_model_name",
    "api_base",
    "timeout",
    "total_deadline",
    "max_attempts",
    "retry_backoff",
    "allow_unredacted",
    "reasoning_effort",
)


def test_the_eval_builds_the_same_openai_client_as_the_app(no_filter_after) -> None:
    settings = _settings()
    script = eval_script.openai_provider(_args(), settings)
    app = _build_openai_provider(settings)
    for name in ATTRIBUTES:
        assert getattr(script, name) == getattr(app, name), name
    assert script.reasoning_effort == "none"


def test_a_temporary_error_can_be_retried_within_the_deadline(no_filter_after) -> None:
    provider = eval_script.openai_provider(_args(), _settings())
    # _with_retries starts another attempt only if a full one still fits.
    assert provider.max_attempts > 1
    assert provider.total_deadline >= 2 * provider.timeout


def test_setup_errors_print_a_message_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys, no_filter_after
) -> None:
    monkeypatch.setattr(eval_script, "load_settings", lambda: _settings(key=None))
    assert asyncio.run(eval_script.run(_args())) == 2
    assert "[!] OpenAI setup failed" in capsys.readouterr().out


@pytest.mark.parametrize("error", [ProviderAuthError("401"), InvalidPromptError("400")])
def test_a_rejected_first_request_stops_the_run(capsys, error) -> None:
    class Rejecting:
        def generate(self, messages, parameters=None):
            raise error

    assert asyncio.run(eval_script.run_cases(_args(), Rejecting())) == 4
    assert "[!] The first request failed" in capsys.readouterr().out


def test_token_estimate_grows_with_the_cases() -> None:
    cases = eval_script.load_jsonl(eval_script.DATASET_PATH)
    articles = eval_script.load_articles()
    one = eval_script.estimated_input_tokens(cases[:1], articles)
    assert one > len(eval_script.SYSTEM_PROMPT) / 4
    assert eval_script.estimated_input_tokens(cases, articles) > 20 * one / 2


def test_old_runs_without_tokens_still_compute() -> None:
    result = {
        "kind": "positive",
        "expected_status": "answered",
        "status": "answered",
        "gold_article": "1",
        "cited_articles": ["1"],
        "gold_cited": True,
        "unsupported_claims": 0,
        "ok": True,
        "attempts": 1,
        "colloquial_terms": [],
        "first_parseable": True,
        "first_valid": True,
        "latency_s": 1.0,
    }
    metrics = eval_script.compute_metrics([result])
    assert (metrics["tokens_input"], metrics["tokens_output"]) == (0, 0)


# --- second review (#599) ---------------------------------------------------


class _QuotaGone:
    """Answers the preflight, then every call is a 429 (quota or outage)."""

    _model_name = "gpt-test"

    def __init__(self) -> None:
        self.calls = 0

    def generate(self, messages, parameters=None) -> LLMResponse:
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(content="{}", model="m", provider="p")
        raise ProviderRateLimitedError("429")

    async def agenerate(self, messages, parameters=None) -> LLMResponse:
        return self.generate(messages, parameters)


class _QuotaGoneRecording(eval_script._Recording, _QuotaGone):
    def __init__(self) -> None:
        super().__init__()
        self._start_recording()


def test_an_outage_stops_the_run_without_writing_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    monkeypatch.setattr(eval_script, "RESULTS_DIR", tmp_path)
    args = _args(label="openai", only=None)
    assert asyncio.run(eval_script.run_cases(args, _QuotaGoneRecording())) == 5
    assert "stopped, ProviderRateLimitedError" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_a_longer_timeout_keeps_room_to_retry(
    monkeypatch: pytest.MonkeyPatch, no_filter_after
) -> None:
    """Runs the real retry loop on a fake clock: all 3 attempts start."""
    from services.llm.providers import local

    provider = eval_script.openai_provider(_args(timeout=120.0), _settings())
    assert provider.timeout == 120.0
    clock = [0.0]
    monkeypatch.setattr(local.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        local.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)
    )
    attempts = []

    def times_out():
        attempts.append(clock[0])
        clock[0] += provider.timeout
        raise TimeoutError("slow")

    with pytest.raises(ProviderTimeoutError):
        provider._with_retries(times_out)
    assert len(attempts) == provider.max_attempts == 3


# --- third review (#599) ------------------------------------------------------


class _Scripted:
    """Answers the preflight, then raises the next error for each case."""

    _model_name = "gpt-test"

    def __init__(self, errors: list[BaseException]) -> None:
        self.script = list(errors)
        self.calls = 0

    def generate(self, messages, parameters=None) -> LLMResponse:
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(content="{}", model="m", provider="p")
        raise self.script.pop(0) if self.script else InvalidPromptError("400")

    async def agenerate(self, messages, parameters=None) -> LLMResponse:
        return self.generate(messages, parameters)


class _ScriptedRecording(eval_script._Recording, _Scripted):
    def __init__(self, errors: list[BaseException]) -> None:
        super().__init__(errors)
        self._start_recording()


def _three_cases(monkeypatch: pytest.MonkeyPatch, tmp_path) -> argparse.Namespace:
    monkeypatch.setattr(eval_script, "RESULTS_DIR", tmp_path)
    ids = [c["id"] for c in eval_script.load_jsonl(eval_script.DATASET_PATH)][:4]
    return _args(label="openai", only=ids)


def test_a_refused_or_rejected_answer_is_a_failed_case_not_an_outage(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    args = _three_cases(monkeypatch, tmp_path)
    # content: null fails LLMResponse validation; a 400 is InvalidPromptError.
    errors = [ValueError("content is null"), InvalidPromptError("400")]
    assert asyncio.run(eval_script.run_cases(args, _ScriptedRecording(errors))) == 0
    assert "stopped" not in capsys.readouterr().out
    assert (tmp_path / "openai.json").exists()


def test_timeouts_in_a_row_stop_the_run_and_keep_the_finished_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    import json

    args = _three_cases(monkeypatch, tmp_path)
    errors = [InvalidPromptError("400")] + [ProviderTimeoutError("slow")] * 3
    assert asyncio.run(eval_script.run_cases(args, _ScriptedRecording(errors))) == 5
    assert "3 network failures or timeouts in a row" in capsys.readouterr().out
    assert not (tmp_path / "openai.json").exists()
    partial = json.loads((tmp_path / "openai.partial.json").read_text("utf-8"))
    # The refused case and the first two timeouts were scored before the stop.
    assert partial["partial"] and len(partial["results"]) == 3
    assert partial["stopped_at"] == args.only[3]


def test_one_timeout_is_scored_and_the_run_goes_on() -> None:
    result = {"ok": False, "_errors": [ProviderTimeoutError("slow")]}
    assert eval_script.stop_reason(result, down_in_a_row=1) is None
    assert eval_script.stop_reason(result, down_in_a_row=3) is not None


def test_the_token_estimate_counts_the_schema_instructions() -> None:
    cases = eval_script.load_jsonl(eval_script.DATASET_PATH)
    articles = eval_script.load_articles()
    sources_only = (
        sum(
            len(eval_script.SYSTEM_PROMPT)
            + len(c["question"])
            + sum(len(ch.text) for ch in eval_script.case_chunks(c, articles))
            for c in cases
        )
        / eval_script.CHARS_PER_TOKEN
    )
    assert eval_script.estimated_input_tokens(cases, articles) > 1.2 * sources_only


# --- approval notes (#599) ----------------------------------------------------


def _refusal() -> Exception:
    """What OpenAI's content: null does to LLMResponse."""
    try:
        LLMResponse(content=None, model="m", provider="p")
    except Exception as exc:
        return exc
    raise AssertionError("content=None was accepted")


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (
            ProviderRateLimitedError("429 insufficient_quota"),
            "ProviderRateLimitedError",
        ),
        (ProviderTimeoutError("timed out"), "ProviderTimeoutError"),
    ],
)
def test_a_failed_first_request_says_so_not_response_format(
    capsys, error, shown
) -> None:
    class Failing(eval_script._Recording):
        _model_name = "gpt-test"

        def __init__(self) -> None:
            self._start_recording()

        def generate(self, messages, parameters=None):
            self.errors.append(error)
            raise error

    assert asyncio.run(eval_script.run_cases(_args(), Failing())) == 4
    out = capsys.readouterr().out
    assert f"[!] The first request failed: {shown}" in out
    assert "response_format" not in out


def test_a_refused_first_request_is_a_message_not_a_traceback(capsys) -> None:
    refusal = _refusal()

    class Refusing:
        def generate(self, messages, parameters=None):
            raise refusal

    assert asyncio.run(eval_script.run_cases(_args(), Refusing())) == 4
    assert "[!] The first request failed: ValidationError" in capsys.readouterr().out


def test_a_reply_clears_earlier_errors() -> None:
    class FlakyThenOk(_FakeBase):
        calls = 0

        def generate(self, messages, parameters=None):
            self.calls += 1
            if self.calls == 1:
                raise ProviderTimeoutError("slow")
            return super().generate(messages, parameters)

    class Recording(eval_script._Recording, FlakyThenOk):
        def __init__(self) -> None:
            super().__init__(
                [TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2)]
            )
            self._start_recording()

    provider = Recording()
    with pytest.raises(ProviderTimeoutError):
        provider.generate([])
    provider.generate([])
    assert provider.errors == []


def test_a_429_raised_as_a_timeout_stops_the_run() -> None:
    import urllib.error

    timeout = ProviderTimeoutError("no time left for another attempt")
    timeout.__cause__ = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
    result = {"ok": False, "_errors": [timeout]}
    assert (
        eval_script.stop_reason(result, down_in_a_row=1)
        == "HTTP 429 (rate limit or quota)"
    )
