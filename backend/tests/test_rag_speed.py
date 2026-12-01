"""Speed options of the RAG chain and model warm-up (SCRUM-462)."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from services.llm.providers.mock import MockLLMProvider
from services.rag.chain import answer_from_sources, answer_question
from services.rag.schemas import AnswerStatus

from app.core import warmup
from app.db.vector_store import EMBEDDING_DIMENSIONS


class Chunk:
    def __init__(self, number: str, text: str) -> None:
        self.id = uuid.uuid4()
        self.source_type = "law"
        self.source_name = "قانون العمل"
        self.article_number = number
        self.source_date = None
        self.url = None
        self.text = text


SOURCES = [(Chunk("111", "يجب الإخطار قبل الإنهاء بشهرين"), 0.1)]


def answer(*claims) -> str:
    return json.dumps(
        {
            "status": "answered",
            "claims": [{"text": t, "source_ids": ids} for t, ids in claims],
            "clarification_question": None,
        },
        ensure_ascii=False,
    )


@pytest.mark.anyio
class TestRepair:
    async def test_without_repair_the_model_is_called_once(self) -> None:
        provider = MockLLMProvider(
            response_sequence=[
                answer(("مهلة الإخطار شهران.", ["S1"]), ("نص مختلق.", ["S9"]))
            ]
        )
        outcome = await answer_from_sources(
            "ما مهلة الإخطار؟", SOURCES, provider=provider, repair=False
        )
        assert len(provider.recorded_calls) == 1
        claims = outcome.answer.claims
        assert [c.supported for c in claims] == [True, False]  # shown, marked

    async def test_with_repair_a_wrong_citation_is_sent_back(self) -> None:
        provider = MockLLMProvider(
            response_sequence=[
                answer(("مهلة الإخطار شهران.", ["S9"])),
                answer(("مهلة الإخطار شهران.", ["S1"])),
            ]
        )
        await answer_from_sources("ما مهلة الإخطار؟", SOURCES, provider=provider)
        assert len(provider.recorded_calls) == 2  # the evaluated behaviour

    async def test_without_repair_non_arabic_claims_are_dropped(self) -> None:
        provider = MockLLMProvider(
            response_sequence=[answer(("The notice is two months.", ["S1"]))]
        )
        outcome = await answer_from_sources(
            "ما مهلة الإخطار؟", SOURCES, provider=provider, repair=False
        )
        assert outcome.answer.status == AnswerStatus.NO_SOURCE


class Embedder:
    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * EMBEDDING_DIMENSIONS


class Retriever:
    def __init__(self, results) -> None:
        self.results = results

    async def retrieve(self, embedding, *, limit):
        return self.results


@pytest.mark.anyio
class TestOnSources:
    async def test_called_with_the_sources_before_the_model(self) -> None:
        seen = []
        provider = MockLLMProvider(
            response_sequence=[answer(("مهلة الإخطار شهران.", ["S1"]))]
        )
        results = [(SOURCES[0][0], 0.1)]
        await answer_question(
            "ما مهلة الإخطار؟",
            embedder=Embedder(),
            retriever=Retriever(results),
            provider=provider,
            min_score=0.0,
            on_sources=lambda found: seen.append((len(provider.recorded_calls), found)),
        )
        assert seen == [(0, results)]  # before any model call

    async def test_not_called_when_refused_before_the_model(self) -> None:
        seen = []
        await answer_question(
            "ما مهلة الإخطار؟",
            embedder=Embedder(),
            retriever=Retriever([]),
            provider=MockLLMProvider(),
            min_score=0.0,
            on_sources=seen.append,
        )
        assert seen == []

    async def test_a_broken_callback_does_not_break_answering(self) -> None:
        def broken(found):
            raise RuntimeError("ui hook failed")

        outcome = await answer_question(
            "ما مهلة الإخطار؟",
            embedder=Embedder(),
            retriever=Retriever([(SOURCES[0][0], 0.1)]),
            provider=MockLLMProvider(
                response_sequence=[answer(("مهلة الإخطار شهران.", ["S1"]))]
            ),
            min_score=0.0,
            on_sources=broken,
        )
        assert outcome.ok


class TestWarmup:
    def settings(self, **overrides):
        base = dict(
            llm_provider="ollama",
            model_warmup=True,
            llm_api_base="http://localhost:11434/v1",
            embedding_api_base=None,
            embedding_model="snowflake-arctic-embed2",
            llm_model="qwen2.5:3b",
            rag_chat_max_claims=3,
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    @pytest.mark.parametrize(
        "overrides", [{"llm_provider": "mock"}, {"model_warmup": False}]
    )
    def test_skipped_when_not_applicable(self, overrides) -> None:
        assert warmup.start_warmup(self.settings(**overrides)) is None

    def test_loads_both_models(self) -> None:
        calls = []

        class Resp:
            def __init__(self, body):
                self.body = body

            def read(self):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return None

        def urlopen(req, timeout):
            body = json.loads(req.data.decode())
            calls.append((req.full_url, body))
            if req.full_url.endswith("/api/embed"):
                vec = [0.1] * EMBEDDING_DIMENSIONS
                return Resp(json.dumps({"embeddings": [vec]}).encode())
            if req.full_url.endswith("/chat/completions"):
                return Resp(
                    json.dumps(
                        {"choices": [{"message": {"content": "{"}}], "model": "m"}
                    ).encode()
                )
            return Resp(b"{}")

        with patch("urllib.request.urlopen", urlopen):
            thread = warmup.start_warmup(self.settings())
            thread.join(timeout=5)
        urls = [u for u, _ in calls]
        assert urls == [
            "http://localhost:11434/api/embed",
            "http://localhost:11434/api/generate",
            "http://localhost:11434/v1/chat/completions",
        ]
        assert calls[1][1] == {"model": "qwen2.5:3b", "prompt": "", "keep_alive": "1h"}
        # The chat's fixed prompt start is read once, for a single token.
        from services.rag.fast import chat_prompt_start

        primed = calls[2][1]
        assert primed["max_tokens"] == 1
        assert primed["messages"][0]["content"] == (chat_prompt_start(3)[0].content)

    def test_failures_are_only_logged(self) -> None:
        def down(req, timeout):
            raise OSError("refused")

        with patch("urllib.request.urlopen", down):
            thread = warmup.start_warmup(self.settings())
            thread.join(timeout=5)
        assert not thread.is_alive()


def test_app_log_lines_are_shown() -> None:
    import logging

    from app.core.logging import configure_logging

    configure_logging("INFO")
    configure_logging("INFO")  # reload: no duplicate handler
    for name in ("app", "services"):
        logger = logging.getLogger(name)
        ours = [h for h in logger.handlers if getattr(h, "_tawkeel", False)]
        assert len(ours) == 1 and logger.isEnabledFor(logging.INFO)
    record = logging.LogRecord(
        "services.rag.fast", logging.INFO, "", 0, "RAG answer: llm_ms=1234", (), None
    )
    assert "services.rag.fast: RAG answer: llm_ms=1234" in ours[0].format(record)
    configure_logging("replace_with_log_level")  # bad value falls back to INFO
    assert logging.getLogger("services").level == logging.INFO
