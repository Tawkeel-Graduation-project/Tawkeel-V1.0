"""Faster chat answers: focused sources, streaming, early stop, cache (SCRUM-462)."""

import asyncio
import json
import time
import uuid

import pytest
from services.llm.models import LLMMessage, LLMStreamChunk
from services.llm.providers.local import LocalLLMProvider
from services.llm.providers.mock import MockLLMProvider
from services.rag.answer_cache import AnswerCache, cacheable, question_key
from services.rag.chain import AnswerFailure, answer_question
from services.rag.fast import (
    ClaimStreamParser,
    focus_text,
    focused_context,
    stream_answer,
    with_chat_rules,
    with_max_claims,
)
from services.rag.prompts import SYSTEM_PROMPT
from services.rag.schemas import (
    AnswerStatus,
    Citation,
    GroundedAnswer,
    GroundedClaim,
    UnsupportedReason,
)
from services.rag.sources import SourceContext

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


SOURCES = [
    (Chunk("111", "يجب الإخطار قبل الإنهاء بشهرين"), 0.1),
    (Chunk("47", "للعامل الحق في إجازة سنوية مدتها 21 يوما"), 0.2),
]


def answer_json(*claims, status: str = "answered") -> str:
    return json.dumps(
        {
            "status": status,
            "claims": [{"text": t, "source_ids": ids} for t, ids in claims],
            "clarification_question": None,
        },
        ensure_ascii=False,
    )


# --- focused sources -----------------------------------------------------------


class TestFocusText:
    ARTICLE = (
        "المادة 47 تنظم الإجازات. "
        "يستحق العامل إجازة سنوية مدتها واحد وعشرون يوما بأجر كامل. "
        "تنظم اللائحة مواعيد العمل الإضافي في المنشآت الصناعية. "
        "تزاد الإجازة السنوية إلى ثلاثين يوما متى أمضى العامل عشر سنوات. "
        "يلتزم صاحب العمل بتوفير وسائل السلامة المهنية."
    )

    def test_short_text_is_unchanged(self) -> None:
        assert focus_text("نص قصير", "سؤال", 100) == "نص قصير"

    def test_keeps_first_sentence_and_the_closest_ones_in_order(self) -> None:
        text = focus_text(self.ARTICLE, "كام يوم إجازة سنوية للعامل؟", 160)
        assert len(text) <= 160
        assert text.startswith("المادة 47 تنظم الإجازات.")
        assert "واحد وعشرون يوما" in text
        assert "السلامة المهنية" not in text
        assert "…" in text

    def test_overlong_first_sentence_is_cut(self) -> None:
        text = focus_text("أ" * 500 + ". ب", "سؤال", 100)
        assert len(text) <= 101 and text.endswith("…")

    def test_prompt_uses_focused_text_but_labels_stay(self) -> None:
        context = SourceContext.from_chunks([(Chunk("47", self.ARTICLE), 0.1)])
        focused = focused_context(context, "إجازة سنوية", 160)
        assert focused.labels == context.labels
        assert len(focused.sources[0].chunk.text) <= 160
        assert focused_context(context, "س", None) is context


def test_max_claims_rule_is_added_after_the_evaluated_prompt() -> None:
    messages = with_max_claims(
        [LLMMessage.system(SYSTEM_PROMPT), LLMMessage.user("س")], 4
    )
    assert messages[0].content.startswith(SYSTEM_PROMPT)
    assert "4 ادعاءات على الأكثر" in messages[0].content
    assert with_max_claims(messages, None) is messages


# --- parsing the stream --------------------------------------------------------


class TestClaimStreamParser:
    def test_finds_each_claim_when_it_closes(self) -> None:
        raw = answer_json(
            ('مهلة الإخطار {شهران} "مهمة".', ["S1"]), ("الإجازة 21 يوما.", ["S2"])
        )
        parser = ClaimStreamParser()
        found = []
        for i, char in enumerate(raw):
            for claim in parser.feed(char):
                found.append((i, claim))
        assert [c["text"] for _, c in found] == [
            'مهلة الإخطار {شهران} "مهمة".',
            "الإجازة 21 يوما.",
        ]
        assert found[0][0] < len(raw) - 30  # before the whole answer is written

    def test_ignores_objects_outside_claims(self) -> None:
        raw = (
            '{"status": "answered", "x": [{"text": "لا"}], '
            '"claims": [{"text": "نعم", "source_ids": []}]}'
        )
        assert [c["text"] for c in ClaimStreamParser().feed(raw)] == ["نعم"]


# --- one streamed call -----------------------------------------------------------


@pytest.mark.anyio
class TestStreamAnswer:
    async def test_each_checked_claim_is_reported_while_writing(self) -> None:
        provider = MockLLMProvider(
            response_sequence=[
                answer_json(("مهلة الإخطار شهران.", ["S1"]), ("كلام بلا سند.", ["S9"]))
            ]
        )
        seen: list[GroundedClaim] = []
        outcome = await stream_answer(
            "ما مهلة الإخطار؟", SOURCES, provider=provider, on_claim=seen.append
        )
        assert [c.supported for c in seen] == [True, False]
        assert seen[1].unsupported_reason == UnsupportedReason.NO_SOURCE_CITED
        assert outcome.ok and outcome.attempts == 1
        assert [c.text for c in outcome.answer.claims] == [c.text for c in seen]
        assert [c.label for c in outcome.answer.citations] == ["S1"]

    async def test_stops_after_max_claims(self) -> None:
        provider = MockLLMProvider(
            response_sequence=[
                answer_json(*[(f"جملة رقم {i}.", ["S1"]) for i in range(1, 7)])
            ]
        )
        seen: list[GroundedClaim] = []
        outcome = await stream_answer(
            "س", SOURCES, provider=provider, max_claims=2, on_claim=seen.append
        )
        assert len(seen) == 2
        assert [c.text for c in outcome.answer.claims] == ["جملة رقم 1.", "جملة رقم 2."]

    async def test_short_rule_and_focused_sources_reach_the_model(self) -> None:
        long_article = "يجب الإخطار. " + "نص طويل جدا عن موضوع آخر. " * 100
        provider = MockLLMProvider(
            response_sequence=[answer_json(("الإخطار واجب.", ["S1"]))]
        )
        await stream_answer(
            "الإخطار",
            [(Chunk("111", long_article), 0.1)],
            provider=provider,
            max_claims=3,
            source_chars=300,
        )
        system, user = provider.recorded_calls[0]
        assert "3 ادعاءات على الأكثر" in system.content
        assert len(user.content) < 700

    async def test_broken_json_keeps_the_finished_claims(self) -> None:
        raw = answer_json(("مهلة الإخطار شهران.", ["S1"]))
        provider = MockLLMProvider(response_sequence=[raw[:-20]])
        outcome = await stream_answer("س", SOURCES, provider=provider)
        assert outcome.ok and [c.text for c in outcome.answer.claims] == [
            "مهلة الإخطار شهران."
        ]

    async def test_broken_json_without_claims_fails(self) -> None:
        provider = MockLLMProvider(response_sequence=["{not json"])
        outcome = await stream_answer("س", SOURCES, provider=provider)
        assert not outcome.ok and outcome.failure == AnswerFailure.INVALID_JSON

    async def test_non_arabic_claims_are_dropped(self) -> None:
        provider = MockLLMProvider(
            response_sequence=[
                answer_json(
                    ("The notice is two months.", ["S1"]),
                    ("مهلة الإخطار شهران.", ["S1"]),
                )
            ]
        )
        seen: list[GroundedClaim] = []
        outcome = await stream_answer(
            "س", SOURCES, provider=provider, on_claim=seen.append
        )
        assert [c.text for c in seen] == ["مهلة الإخطار شهران."]
        assert len(outcome.answer.claims) == 1

    async def test_clarification_is_kept(self) -> None:
        raw = json.dumps(
            {
                "status": "needs_clarification",
                "claims": [],
                "clarification_question": "هل أنت عامل بعقد؟",
            },
            ensure_ascii=False,
        )
        outcome = await stream_answer(
            "س", SOURCES, provider=MockLLMProvider(response_sequence=[raw])
        )
        assert outcome.answer.status == AnswerStatus.NEEDS_CLARIFICATION

    async def test_provider_down_fails_cleanly(self) -> None:
        outcome = await stream_answer(
            "س", SOURCES, provider=MockLLMProvider(should_fail=True)
        )
        assert not outcome.ok and outcome.failure == AnswerFailure.PROVIDER_UNAVAILABLE

    async def test_a_broken_callback_does_not_break_answering(self) -> None:
        def boom(claim):
            raise RuntimeError("ui")

        provider = MockLLMProvider(
            response_sequence=[answer_json(("مهلة الإخطار شهران.", ["S1"]))]
        )
        outcome = await stream_answer("س", SOURCES, provider=provider, on_claim=boom)
        assert outcome.ok


# --- the cache -----------------------------------------------------------------


def good_answer(text: str = "مهلة الإخطار شهران.") -> GroundedAnswer:
    return GroundedAnswer(
        status=AnswerStatus.ANSWERED,
        claims=[GroundedClaim(text=text, source_ids=["S1"], supported=True)],
        citations=[
            Citation(
                label="S1",
                chunk_id=uuid.uuid4(),
                source_type="law",
                source_name="قانون العمل",
                article_number="111",
                excerpt="يجب الإخطار",
            )
        ],
    )


VEC = [1.0, 0.0, 0.0]


class TestAnswerCache:
    def test_same_question_and_sources_is_a_hit(self) -> None:
        cache = AnswerCache()
        assert cache.store("ما مهلة الإخطار؟", VEC, ["a", "b"], "qwen", good_answer())
        hit = cache.lookup("ما  مهلةُ الإخطار", [0.0, 1.0, 0.0], ["a", "b"], "qwen")
        assert hit is not None and hit.claims[0].text == "مهلة الإخطار شهران."

    def test_reworded_question_needs_close_embedding(self) -> None:
        cache = AnswerCache(similarity=0.95)
        cache.store("ما مهلة الإخطار؟", VEC, ["a"], "qwen", good_answer())
        assert cache.lookup("قبلها بكام يوم؟", [0.99, 0.05, 0.0], ["a"], "qwen")
        assert cache.lookup("قبلها بكام يوم؟", [0.7, 0.7, 0.0], ["a"], "qwen") is None

    def test_other_sources_or_model_is_a_miss(self) -> None:
        cache = AnswerCache()
        cache.store("س", VEC, ["a", "b"], "qwen", good_answer())
        assert cache.lookup("س", VEC, ["b", "a"], "qwen") is None
        assert cache.lookup("س", VEC, ["a", "b"], "qwen7b") is None

    def test_only_fully_supported_answers_are_saved(self) -> None:
        partly = GroundedAnswer(
            status=AnswerStatus.ANSWERED,
            claims=[
                *good_answer().claims,
                GroundedClaim(
                    text="بلا سند",
                    supported=False,
                    unsupported_reason=UnsupportedReason.NO_SOURCE_CITED,
                ),
            ],
            citations=good_answer().citations,
            has_unsupported_claims=True,
        )
        assert not cacheable(partly)
        assert not cacheable(GroundedAnswer(status=AnswerStatus.NO_SOURCE))
        cache = AnswerCache()
        assert not cache.store("س", VEC, ["a"], "m", partly)
        assert len(cache) == 0

    def test_saved_to_a_file_and_loaded_again(self, tmp_path) -> None:
        path = tmp_path / "cache" / "answers.json"
        AnswerCache(path).store("س", VEC, ["a"], "m", good_answer())
        assert AnswerCache(path).lookup("س", VEC, ["a"], "m") is not None

    def test_a_broken_file_is_ignored(self, tmp_path) -> None:
        path = tmp_path / "answers.json"
        path.write_text("{broken", encoding="utf-8")
        assert len(AnswerCache(path)) == 0

    def test_oldest_entries_are_dropped(self) -> None:
        cache = AnswerCache(max_entries=2)
        for q in ["واحد", "اثنين", "ثلاثة"]:
            cache.store(q, VEC, [q], "m", good_answer())
        assert len(cache) == 2
        assert cache.lookup("واحد", VEC, ["واحد"], "m") is None

    def test_question_key_ignores_punctuation_and_letter_forms(self) -> None:
        assert question_key("ليَّا كام يوم إجازة؟") == question_key("ليا كام يوم اجازة")


class Embedder:
    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * EMBEDDING_DIMENSIONS


class Retriever:
    async def retrieve(self, embedding, *, limit):
        return SOURCES[:limit]


@pytest.mark.anyio
class TestChainWithCache:
    async def _ask(self, provider, cache, **kwargs):
        return await answer_question(
            "ما مهلة الإخطار؟",
            embedder=Embedder(),
            retriever=Retriever(),
            provider=provider,
            top_k=2,
            min_score=0.0,
            cache=cache,
            **kwargs,
        )

    async def test_second_ask_comes_from_the_cache(self) -> None:
        cache = AnswerCache()
        provider = MockLLMProvider(
            response_sequence=[answer_json(("مهلة الإخطار شهران.", ["S1"]))]
        )
        first = await self._ask(provider, cache, max_claims=4)
        assert first.ok and len(cache) == 1
        seen: list[GroundedClaim] = []
        second = await self._ask(provider, cache, max_claims=4, on_claim=seen.append)
        assert second.ok and second.attempts == 0
        assert len(provider.recorded_calls) == 1  # the model was not asked again
        assert [c.text for c in seen] == ["مهلة الإخطار شهران."]

    @pytest.mark.parametrize("speed", [{"max_claims": 4}, {}], ids=["fast", "full"])
    async def test_a_fallback_answer_is_not_saved(self, speed) -> None:
        """SCRUM-487 review: the local model's answer must not be cached under
        the primary's key; the request's own tracker still sees it."""
        from services.llm import fallback

        class AnsweredByFallback(MockLLMProvider):
            def generate(self, *args, **kwargs):
                fallback._mark_degraded()
                return super().generate(*args, **kwargs)

            def stream(self, *args, **kwargs):
                fallback._mark_degraded()
                return super().stream(*args, **kwargs)

        cache = AnswerCache()
        provider = AnsweredByFallback(
            response_sequence=[answer_json(("مهلة الإخطار شهران.", ["S1"]))] * 2
        )
        with fallback.track_degraded() as request:
            outcome = await self._ask(provider, cache, **speed)
        assert outcome.ok and len(cache) == 0
        assert request.used  # the route still marks the reply degraded

    async def test_without_speed_options_the_evaluated_chain_runs(self) -> None:
        provider = MockLLMProvider(
            response_sequence=[answer_json(("مهلة الإخطار شهران.", ["S1"]))]
        )
        outcome = await self._ask(provider, None)
        assert outcome.ok
        assert "ادعاءات على الأكثر" not in provider.recorded_calls[0][0].content


# --- stopping the local model ----------------------------------------------------


@pytest.mark.anyio
async def test_local_astream_stops_reading_when_the_caller_stops(monkeypatch) -> None:
    produced: list[int] = []
    closed = asyncio.Event()
    loop = asyncio.get_running_loop()

    def fake_stream(self, messages, parameters=None):
        try:
            for i in range(1000):
                produced.append(i)
                time.sleep(0.001)  # tokens arrive over time
                yield LLMStreamChunk(delta=str(i))
        finally:
            loop.call_soon_threadsafe(closed.set)

    monkeypatch.setattr(LocalLLMProvider, "stream", fake_stream)
    stream = LocalLLMProvider().astream([LLMMessage.user("س")])
    async for chunk in stream:
        if chunk.delta == "2":
            break
    await stream.aclose()
    await asyncio.wait_for(closed.wait(), 2)
    assert len(produced) < 1000


# --- clarifications (one at most) ------------------------------------------------


def clarification_json(question: str) -> str:
    return json.dumps(
        {
            "status": "needs_clarification",
            "claims": [],
            "clarification_question": question,
        },
        ensure_ascii=False,
    )


def test_chat_rules_for_clarifications() -> None:
    base = [LLMMessage.system(SYSTEM_PROMPT), LLMMessage.user("س")]
    rarely = with_chat_rules(base, 4, True)[0].content
    never = with_chat_rules(base, 4, False)[0].content
    assert "غير مفهوم إطلاقاً" in rarely and "لا تطلب توضيحاً مرة أخرى" in never
    assert with_chat_rules(base, None, None) is base


@pytest.mark.anyio
class TestClarifications:
    async def test_asking_again_after_a_clarification_becomes_no_source(self) -> None:
        provider = MockLLMProvider(response_sequence=[clarification_json("تقصد إيه؟")])
        outcome = await stream_answer(
            "س", SOURCES, provider=provider, allow_clarification=False
        )
        assert outcome.answer.status == AnswerStatus.NO_SOURCE
        assert "لا تطلب توضيحاً مرة أخرى" in provider.recorded_calls[0][0].content

    async def test_clarification_with_english_words_is_replaced(self) -> None:
        provider = MockLLMProvider(
            response_sequence=[clarification_json("هل السؤال ي refer إلى حالة معينة؟")]
        )
        outcome = await stream_answer(
            "س", SOURCES, provider=provider, allow_clarification=True
        )
        assert outcome.answer.status == AnswerStatus.NEEDS_CLARIFICATION
        assert "refer" not in outcome.answer.clarification_question

    async def test_stray_field_on_a_refusal_is_not_a_failure(self) -> None:
        raw = json.dumps(
            {"status": "no_source", "claims": [], "clarification_question": ""}
        )
        outcome = await stream_answer(
            "س", SOURCES, provider=MockLLMProvider(response_sequence=[raw])
        )
        assert outcome.ok and outcome.answer.status == AnswerStatus.NO_SOURCE

    async def test_stray_claims_on_a_clarification_keep_the_question(self) -> None:
        raw = json.dumps(
            {
                "status": "needs_clarification",
                "claims": [],
                "clarification_question": "تقصد المرتب الشهري؟",
                "extra": 1,
            },
            ensure_ascii=False,
        )
        outcome = await stream_answer(
            "س", SOURCES, provider=MockLLMProvider(response_sequence=[raw])
        )
        assert outcome.answer.clarification_question == "تقصد المرتب الشهري؟"


# --- retrieval confidence uses similarity, not distance ---------------------------


class DistanceRetriever:
    """Returns cosine distances, like PgVectorRetriever."""

    def __init__(self, *distances: float) -> None:
        self.distances = distances

    async def retrieve(self, embedding, *, limit):
        return [
            (chunk, d) for (chunk, _), d in zip(SOURCES, self.distances, strict=False)
        ]


@pytest.mark.anyio
class TestConfidenceGate:
    async def _ask(self, *distances: float):
        provider = MockLLMProvider(
            response_sequence=[answer_json(("مهلة الإخطار شهران.", ["S1"]))]
        )
        outcome = await answer_question(
            "ما مهلة الإخطار؟",
            embedder=Embedder(),
            retriever=DistanceRetriever(*distances),
            provider=provider,
            top_k=2,
            min_score=0.5,
        )
        return outcome, provider

    async def test_close_article_is_answered(self) -> None:
        # Closest distance 0.2 = confidence 0.8, even though the second is far.
        outcome, provider = await self._ask(0.2, 0.9)
        assert outcome.answer.status == AnswerStatus.ANSWERED
        assert len(provider.recorded_calls) == 1

    async def test_only_far_articles_is_no_source_without_the_model(self) -> None:
        # Distances 0.7 and 0.8 = confidence 0.3 and 0.2: the old gate took the
        # largest distance (0.8) as the confidence and answered.
        outcome, provider = await self._ask(0.7, 0.8)
        assert outcome.answer.status == AnswerStatus.NO_SOURCE
        assert provider.recorded_calls == []


def test_short_plain_sentences_rule() -> None:
    rule = with_chat_rules([LLMMessage.user("س")], 3)[0].content
    assert "3 ادعاءات على الأكثر" in rule
    assert "لا تقطع جملة المادة ولا تحذف شروطها" in rule and "no_source" in rule


def test_prompt_start_matches_a_real_question() -> None:
    """The warm-up must read exactly the system message real questions use."""
    from services.llm.structured import _with_schema_instructions
    from services.rag.fast import chat_prompt_start
    from services.rag.prompts import build_messages
    from services.rag.schemas import LegalAnswer

    real = _with_schema_instructions(
        with_chat_rules(
            build_messages("سؤال حقيقي", SourceContext.from_chunks(SOURCES)), 3, True
        ),
        LegalAnswer,
    )
    assert chat_prompt_start(3)[0].content == real[0].content


@pytest.mark.anyio
async def test_cached_answers_from_older_rules_are_not_reused(monkeypatch) -> None:
    """1 Dec: answers saved before a rule change were replayed after it."""
    import services.rag.chain as chain_module

    cache = AnswerCache()
    first = MockLLMProvider(
        response_sequence=[answer_json(("مهلة الإخطار شهران.", ["S1"]))]
    )
    ask = TestChainWithCache()._ask
    assert (await ask(first, cache, max_claims=3)).attempts == 1
    assert (await ask(first, cache, max_claims=3)).attempts == 0  # same rules: hit

    monkeypatch.setattr(chain_module, "prompt_version", lambda *a: "new-rules")
    second = MockLLMProvider(
        response_sequence=[answer_json(("مهلة الإخطار شهران كاملين.", ["S1"]))]
    )
    outcome = await ask(second, cache, max_claims=3)
    assert outcome.attempts == 1 and len(second.recorded_calls) == 1


def test_prompt_version_changes_with_the_rules() -> None:
    from services.rag.fast import prompt_version

    assert prompt_version(3, 1000) == prompt_version(3, 1000)
    assert prompt_version(3, 1000) != prompt_version(4, 1000)
    assert prompt_version(3, 1000) != prompt_version(3, 600)


@pytest.mark.anyio
async def test_a_cancelled_retrieval_waits_for_its_thread(monkeypatch):
    """Review fix (SCRUM-542): the thread still uses the session after a
    cancel, so the credit refund must not run on it until the thread is done."""
    import threading

    from services.rag import retrieval

    started, release, finished = threading.Event(), threading.Event(), []

    def search(session, embedding, *, limit):
        started.set()
        release.wait(5)
        finished.append(True)
        return []

    monkeypatch.setattr(retrieval, "search_legal_chunks", search)
    task = asyncio.ensure_future(
        retrieval.PgVectorRetriever(object()).retrieve([0.0], limit=1)
    )
    while not started.is_set():
        await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()  # cancelled twice: still waits
    await asyncio.sleep(0.05)
    assert not task.done()  # the thread is still using the session
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == [True]
