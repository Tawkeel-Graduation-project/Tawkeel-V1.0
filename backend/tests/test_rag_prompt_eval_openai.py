"""SCRUM-486: the prompt evaluation can run on OpenAI.

No network: these check the recording, the token estimate and the guards.
"""

from __future__ import annotations

import pytest
from services.llm.exceptions import LLMConfigurationError
from services.llm.models import LLMResponse, TokenUsage
from services.llm.outbound import register_outbound_filter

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


def test_openai_run_needs_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    args = eval_script.argparse.Namespace(model="gpt-test", api_base=None, timeout=30.0)
    try:
        with pytest.raises(LLMConfigurationError, match="OPENAI_API_KEY"):
            eval_script.openai_provider(args)
    finally:
        register_outbound_filter(None)  # openai_provider registers one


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
