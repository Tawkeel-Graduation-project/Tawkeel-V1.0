"""Faster chat answers: focused sources, streaming, early stop, cache (SCRUM-462)."""

import asyncio
import json
import time
import uuid

import pytest
from services.llm.models import LLMMessage, LLMStreamChunk
from services.llm.providers.local import LocalLLMProvider
from services.llm.providers.mock import MockLLMProvider
from services.rag.answer_cache import (
    CACHE_SCHEMA_VERSION,
    SUGGESTED_QUESTIONS,
    AnswerCache,
    cacheable,
    contains_personal_data,
    purge_legacy_answer_cache,
    question_key,
    question_key_hash,
)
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

    def test_notes_are_kept_whole_on_top_of_the_limit(self) -> None:
        note = "(ملاحظة: قضت المحكمة (العليا) بعدم دستورية المادة. المصدر: حكم؛ جريدة)"
        text = focus_text(f"{self.ARTICLE}\n{note}", "إجازة سنوية", 160)
        assert text == f"{focus_text(self.ARTICLE, 'إجازة سنوية', 160)}\n{note}"
        short = f"{self.ARTICLE}\n{note}"
        assert focus_text(short, "س", len(self.ARTICLE)) == short
        long_start = focus_text("أ" * 500 + f"\n{note}", "س", 100)
        assert long_start.endswith(f"…\n{note}")

    def test_a_list_stays_with_the_line_that_introduces_it(self) -> None:
        article = (
            "تنظم المادة الحضانة. "
            "تثبت الحضانة على الترتيب التالي:\nالجدة، فالأخت، فالخالة.\n"
            "تنشر القرارات في الجريدة الرسمية بعد اعتمادها من الوزير المختص."
        )
        text = focus_text(article, "ترتيب الحضانة", 100)
        assert "على الترتيب التالي: الجدة، فالأخت، فالخالة." in text
        assert "الجريدة الرسمية" not in text

    def test_an_opening_list_leaves_room_for_the_answer(self) -> None:
        listed = "حق في كذا، " * 84 + "وحق أخير."  # about 930 characters
        deadline = "ميعاد الاعتراض ثلاثون يوما من تاريخ الإعلان."
        article = f"تكون الحقوق الآتية:\n{listed}\n{deadline}"
        assert 900 < len(listed) < 960
        text = focus_text(article, "ميعاد الاعتراض كام يوم؟", 1000)
        assert deadline in text
        assert len(text) <= 1000

    def test_a_list_number_stays_with_its_item(self) -> None:
        article = (
            "يجوز الفصل في الحالات الآتية : 1. إذا قدم العامل مستندات مزورة . "
            "2. إذا أفشى العامل الأسرار . 3. إذا تغيب العامل عن العمل مدة طويلة ."
        )
        text = focus_text(article, "أفشى الأسرار", 130)
        assert "الآتية : 1. إذا قدم" in text
        assert "2. إذا أفشى العامل الأسرار" in text
        assert "3." not in text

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
        starter = SUGGESTED_QUESTIONS[1]  # "ليا كام يوم إجازة في السنة؟"
        assert cache.store(starter, VEC, ["a", "b"], "qwen", good_answer())
        hit = cache.lookup(
            "ليَّا  كام يوم اجازة في السنة", [0.0, 1.0, 0.0], ["a", "b"], "qwen"
        )
        assert hit is not None and hit.claims[0].text == "مهلة الإخطار شهران."

    def test_reworded_question_needs_close_embedding(self) -> None:
        cache = AnswerCache(similarity=0.95)
        cache.store(SUGGESTED_QUESTIONS[0], VEC, ["a"], "qwen", good_answer())
        assert cache.lookup("قبلها بكام يوم؟", [0.99, 0.05, 0.0], ["a"], "qwen")
        assert cache.lookup("قبلها بكام يوم؟", [0.7, 0.7, 0.0], ["a"], "qwen") is None

    def test_other_sources_or_model_is_a_miss(self) -> None:
        cache = AnswerCache()
        starter = SUGGESTED_QUESTIONS[1]
        cache.store(starter, VEC, ["a", "b"], "qwen", good_answer())
        assert cache.lookup(starter, VEC, ["b", "a"], "qwen") is None
        assert cache.lookup(starter, VEC, ["a", "b"], "qwen7b") is None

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
        assert not cache.store(SUGGESTED_QUESTIONS[1], VEC, ["a"], "m", partly)
        assert len(cache) == 0

    def test_saved_to_a_file_and_loaded_again(self, tmp_path) -> None:
        path = tmp_path / "cache" / "answers.json"
        starter = SUGGESTED_QUESTIONS[1]
        assert AnswerCache(path).store(starter, VEC, ["a"], "m", good_answer())
        assert AnswerCache(path).lookup(starter, VEC, ["a"], "m") is not None

    def test_a_broken_file_is_ignored_and_deleted(self, tmp_path) -> None:
        path = tmp_path / "answers.json"
        path.write_text("{broken", encoding="utf-8")
        assert len(AnswerCache(path)) == 0
        assert not path.exists()

    def test_oldest_entries_are_dropped(self) -> None:
        cache = AnswerCache(max_entries=2)
        for q in SUGGESTED_QUESTIONS[:3]:
            assert cache.store(q, VEC, [q], "m", good_answer())
        assert len(cache) == 2
        assert (
            cache.lookup(SUGGESTED_QUESTIONS[0], VEC, [SUGGESTED_QUESTIONS[0]], "m")
            is None
        )

    def test_question_key_ignores_punctuation_and_letter_forms(self) -> None:
        assert question_key("ليَّا كام يوم إجازة؟") == question_key("ليا كام يوم اجازة")


class Embedder:
    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * EMBEDDING_DIMENSIONS


class MappedEmbedder:
    """Returns caller-specified vectors per question so tests can force either
    exact cosine=1.0 collisions (proving lookup PII bypass) or orthogonal
    vectors (proving distinct user/PII embeddings are never stored)."""

    def __init__(self, vectors: dict[str, list[float]], default: list[float]) -> None:
        self._vectors = vectors
        self._default = default

    async def embed_query(self, text: str) -> list[float]:
        return list(self._vectors.get(text, self._default))


def _unit_vec(index: int, value: float = 1.0) -> list[float]:
    vec = [0.0] * EMBEDDING_DIMENSIONS
    vec[index] = value
    return vec


class Retriever:
    async def retrieve(self, embedding, *, limit):
        return SOURCES[:limit]


@pytest.mark.anyio
class TestChainWithCache:
    async def _ask(
        self, provider, cache, question: str = SUGGESTED_QUESTIONS[0], **kwargs
    ):
        return await answer_question(
            question,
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


# --- answer cache PII protection (SCRUM-691) -------------------------------------


class TestAnswerCachePiiProtection:
    """SCRUM-691: cache only fixed suggested questions; personal details never
    enter memory or disk cache."""

    @pytest.mark.parametrize(
        ("question", "canary"),
        [
            ("ما شروط استحقاق بدل السفر في المصنع؟", "بدل السفر"),
            ("محمود سعيد اتفصل من الشغل من غير إنذار", "محمود سعيد"),
            ("سارة منصور، ليا كام يوم إجازة في السنة؟", "سارة منصور"),
            ("أنا محمود سعيد، ليا حق في إيه؟", "محمود سعيد"),
        ],
    )
    def test_scrum_691_arbitrary_user_typed_questions_are_never_cached(
        self, tmp_path, question: str, canary: str
    ) -> None:
        """Option B: no user-typed question, embedding, or answer is ever stored."""
        # 1. On an empty cache, storing a non-suggested question does not create
        # any entry or file.
        empty_path = tmp_path / "empty.json"
        empty_cache = AnswerCache(empty_path)
        distinct_vec = [0.123456, 0.654321, 0.111111]
        answer = good_answer("إجابة مخصصة للمستخدم.")
        assert not empty_cache.store(question, distinct_vec, ["a"], "qwen", answer)
        assert len(empty_cache) == 0
        assert not empty_path.exists()

        # 2. On a pre-warmed cache, neither the canary text, its hash, its
        # distinct embedding, nor its answer ever reaches memory or disk.
        warmed_path = tmp_path / "rag_answers.json"
        cache = AnswerCache(warmed_path)
        assert cache.store(SUGGESTED_QUESTIONS[0], VEC, ["a"], "qwen", good_answer())
        assert not cache.store(question, distinct_vec, ["a"], "qwen", answer)
        assert len(cache) == 1
        raw_file = warmed_path.read_text(encoding="utf-8")
        for leaked in (
            canary,
            question,
            question_key_hash(question),
            "0.123456",
            "إجابة مخصصة للمستخدم",
        ):
            assert leaked not in raw_file
            assert all(
                leaked not in json.dumps(entry, ensure_ascii=False)
                for entry in cache._entries.values()
            )

    @pytest.mark.parametrize(
        ("question", "canary"),
        [
            ("الأستاذ كريم عادل يسأل عن مهلة الإخطار", "كريم عادل"),
            ("الأُستاذ كَريم عادل يسأل عن مهلة الإخطار", "كَريم عادل"),
            ("الموكل حسام محمود اتفصل تعسفياً", "حسام محمود"),
            ("اسمي سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("اسمى سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("اسْمِي سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("اسـمي سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("ٱسمي سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("بإسمي سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("أنا سارة منصور ما مهلة الإخطار؟", "سارة منصور"),
            ("أنا موظف واسمي سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("أنا رقمي 01012345678، ما مهلة الإخطار؟", "01012345678"),
            ("فاسمي أحمد علي، ما مهلة الإخطار؟", "أحمد علي"),
            ("اسمي/سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("اسمي\u200b سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("اسمي د. كريم عادل، ما مهلة الإخطار؟", "كريم عادل"),
            ("الاسم: كريم عادل، ما مهلة الإخطار؟", "كريم عادل"),
            ("الاسم كريم عادل، ما مهلة الإخطار؟", "كريم عادل"),
            ("My name is Youssef Nabil, what is the notice period?", "Youssef Nabil"),
            ("My name's Youssef Nabil, what is the notice period?", "Youssef Nabil"),
            ("I am Youssef Nabil, what is the notice period?", "Youssef Nabil"),
            ("My name is A. Mansour, what is the notice period?", "Mansour"),
            ("رقمي 01012345678، ما مهلة الإخطار؟", "01012345678"),
            ("رقمي 010\u200e12345678، ما مهلة الإخطار؟", "12345678"),
            ("رقمي 010\u061c12345678 ايه", "12345678"),
            ("رقمي 010\u00ad12345678 ايه", "12345678"),
            ("تليفوني ٠١٠١٢٣٤٥٦٧٨، ليا كام يوم إجازة؟", "٠١٠١٢٣٤٥٦٧٨"),
            ("رقمي القومي 29901011234567، هل يجوز فصلي؟", "29901011234567"),
            ("رقمي القومي 2990101\u200e1234567، هل يجوز فصلي؟", "1234567"),
            ("بريدي hala.mansour@example.com، ما مهلة الإخطار؟", "hala.mansour"),
            ("تواصل معي على hala.mansour@example.com.", "hala.mansour"),
            ("عنواني شارع التحرير 15 الجيزة، ليا حق في إيه؟", "التحرير"),
        ],
    )
    def test_scrum_691_pii_questions_are_never_cached_or_looked_up(
        self, tmp_path, question: str, canary: str
    ) -> None:
        path = tmp_path / "rag_answers.json"
        cache = AnswerCache(path)
        assert contains_personal_data(question)

        # Store a fixed starter question first with the same embedding to prove
        # explicit PII questions do not even read from the cache. Bare "أنا ..."
        # without explicit intro/structured PII is controlled by store().
        assert cache.store(SUGGESTED_QUESTIONS[1], VEC, ["a"], "qwen", good_answer())
        assert len(cache) == 1

        is_bare_ana_only = question == "أنا سارة منصور ما مهلة الإخطار؟"
        if not is_bare_ana_only:
            assert cache.lookup(question, VEC, ["a"], "qwen") is None
        assert not cache.store(question, VEC, ["a"], "qwen", good_answer())
        assert len(cache) == 1

        raw_file = path.read_text(encoding="utf-8")
        assert canary not in raw_file
        assert question not in raw_file
        assert question_key_hash(question) not in raw_file
        assert all(
            canary not in json.dumps(entry, ensure_ascii=False)
            for entry in cache._entries.values()
        )

    def test_scrum_691_in_memory_cache_never_stores_pii(self) -> None:
        cache = AnswerCache(path=None)
        pii_q = "اسمي كريم عادل ورقمي 01012345678، ما مهلة الإخطار؟"
        assert not cache.store(pii_q, VEC, ["a"], "qwen", good_answer())
        assert len(cache) == 0
        assert cache.lookup(pii_q, VEC, ["a"], "qwen") is None

    def test_scrum_691_suggested_questions_stay_cacheable(self) -> None:
        from scripts import warm_answer_cache

        assert warm_answer_cache.SUGGESTED_QUESTIONS is SUGGESTED_QUESTIONS
        for q in SUGGESTED_QUESTIONS:
            assert not contains_personal_data(q), q

    def test_scrum_691_corpus_an_tareeq_citations_and_questions_cache_cleanly(
        self, tmp_path
    ) -> None:
        """PR #597 review #5: 'عن طريق' idiom in Law 14/2025 excerpts and
        ordinary questions must not trigger the street-name address rule,
        while a genuine street address in the same sentence is still caught."""
        assert not contains_personal_data("هل يجوز الفصل عن طريق الواتساب؟")
        assert not contains_personal_data("هل يجوز الفصل عَن طَريق الواتساب؟")
        assert not contains_personal_data("أنا موظف في شركة، ليا كام يوم إجازة؟")
        assert contains_personal_data("عنواني طريق النصر 15 القاهرة")
        assert contains_personal_data(
            "اتواصلت عن طريق الواتساب وعنواني شارع التحرير 15 الجيزة"
        )
        assert contains_personal_data("أعمل عن طريق شركة في شارع التحرير 15 الجيزة")
        assert contains_personal_data("بعت الورق عن طريق مكتب في ميدان الدقي 5")

        path = tmp_path / "rag_answers.json"
        cache = AnswerCache(path)
        base_cit = good_answer().citations[0]
        corpus_cit = base_cit.model_copy(
            update={
                "article_number": "40",
                "excerpt": "يجوز التقديم عن طريق وزارة العمل أو المنصة الإلكترونية.",
            }
        )
        ans = GroundedAnswer(
            status=AnswerStatus.ANSWERED,
            claims=good_answer().claims,
            citations=[corpus_cit],
            has_unsupported_claims=False,
        )
        assert cache.store(SUGGESTED_QUESTIONS[0], VEC, ["a"], "qwen", ans)
        assert len(cache) == 1
        assert len(AnswerCache(path)) == 1

    @pytest.mark.parametrize(
        "claim_text",
        [
            "يحق للسيد كريم عادل التواصل على 01012345678.",
            "أرسل الشكوى من بريدك hala.mansour@example.com.",
        ],
    )
    def test_scrum_691_answer_containing_pii_is_never_cached(
        self, tmp_path, claim_text: str
    ) -> None:
        path = tmp_path / "rag_answers.json"
        cache = AnswerCache(path)
        pii_answer = GroundedAnswer(
            status=AnswerStatus.ANSWERED,
            claims=[GroundedClaim(text=claim_text, supported=True, source_ids=["S1"])],
            citations=good_answer().citations,
            has_unsupported_claims=False,
        )
        assert not cache.store(SUGGESTED_QUESTIONS[0], VEC, ["a"], "qwen", pii_answer)
        assert len(cache) == 0
        assert not path.exists()

    def test_scrum_691_non_finite_or_empty_embedding_is_refused(self, tmp_path) -> None:
        path = tmp_path / "rag_answers.json"
        cache = AnswerCache(path)
        assert not cache.store(SUGGESTED_QUESTIONS[0], [], ["a"], "qwen", good_answer())
        assert not cache.store(
            SUGGESTED_QUESTIONS[0], [float("nan"), 0.0], ["a"], "qwen", good_answer()
        )
        assert len(cache) == 0
        assert not path.exists()

    def test_scrum_691_clean_entries_store_hash_not_raw_question_text(
        self, tmp_path
    ) -> None:
        import os

        path = tmp_path / "rag_answers.json"
        raw_question = SUGGESTED_QUESTIONS[1]
        cache = AnswerCache(path)
        assert cache.store(raw_question, VEC, ["a"], "qwen", good_answer())

        raw_file = path.read_text(encoding="utf-8")
        payload = json.loads(raw_file)
        assert payload["version"] == CACHE_SCHEMA_VERSION
        assert len(payload["entries"]) == 1
        entry = payload["entries"][0]
        assert "key" not in entry
        assert entry["key_hash"] == question_key_hash(raw_question)
        assert raw_question not in raw_file
        assert question_key(raw_question) not in raw_file
        if os.name != "nt":
            assert (path.stat().st_mode & 0o077) == 0

        reloaded = AnswerCache(path)
        assert len(reloaded) == 1
        assert reloaded.lookup(raw_question, [0.0, 1.0, 0.0], ["a"], "qwen") is not None

    @pytest.mark.parametrize("legacy_payload", [{}, {"version": 1}])
    def test_scrum_691_legacy_v1_cache_file_and_tmp_are_ignored_and_deleted(
        self, tmp_path, legacy_payload: dict
    ) -> None:
        path = tmp_path / "rag_answers.json"
        legacy_tmp = tmp_path / "rag_answers.json.tmp"
        legacy_entry = {
            "key": "اسمي احمد محمود رقمي 01012345678 ما مهلة الاخطار",
            "model": "qwen",
            "source_ids": ["a"],
            "embedding": VEC,
            "answer": good_answer().model_dump(mode="json"),
            "saved_at": 1_700_000_000,
        }
        body = {**legacy_payload, "entries": [legacy_entry]}
        path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        legacy_tmp.write_text('{"entries": []}', encoding="utf-8")

        cache = AnswerCache(path)
        assert len(cache) == 0
        assert not path.exists()
        assert not legacy_tmp.exists()

    def test_scrum_691_startup_purge_deletes_v1_even_when_cache_disabled(
        self, tmp_path
    ) -> None:
        path = tmp_path / "rag_answers.json"
        legacy_tmp = tmp_path / "rag_answers.json.tmp"
        path.write_text(
            json.dumps(
                {
                    "entries": [
                        {
                            "key": "اسمي كريم عادل 01012345678",
                            "model": "qwen",
                            "source_ids": ["a"],
                            "embedding": VEC,
                            "answer": good_answer().model_dump(mode="json"),
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        legacy_tmp.write_text("partial", encoding="utf-8")

        assert purge_legacy_answer_cache(path) is True
        assert not path.exists()
        assert not legacy_tmp.exists()

    def test_scrum_691_purge_handles_permission_error_without_raising(
        self, tmp_path, monkeypatch, caplog
    ) -> None:
        """PR #597 review #1: unreadable cache dir must not crash lifespan."""
        import logging
        from pathlib import Path

        path = tmp_path / "rag_answers.json"

        def denied(_self) -> bool:
            raise PermissionError("CANARY_SECRET_DIR")

        monkeypatch.setattr(Path, "exists", denied)
        with caplog.at_level(logging.WARNING, logger="services.rag.answer_cache"):
            assert purge_legacy_answer_cache(path) is False
            cache = AnswerCache(path)
        assert len(cache) == 0
        assert any("PermissionError" in r.getMessage() for r in caplog.records)
        assert all("CANARY_SECRET_DIR" not in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        "truncated_bytes",
        [
            b'{"entries": [{"key": "raw ascii v1',
            '{"entries": [{"key": "اسمي سارة'.encode("utf-8")[:-1],
        ],
    )
    def test_scrum_691_damaged_v1_file_is_deleted_by_purge_and_loader(
        self, tmp_path, truncated_bytes: bytes
    ) -> None:
        """PR #597 review #2: truncated/corrupt v1 JSON (including mid-UTF-8
        Arabic bytes) never raises and is deleted from disk."""
        p1 = tmp_path / "purge_damaged.json"
        p1.write_bytes(truncated_bytes)
        assert purge_legacy_answer_cache(p1) is True
        assert not p1.exists()

        p2 = tmp_path / "load_damaged.json"
        p2.write_bytes(truncated_bytes)
        assert len(AnswerCache(p2)) == 0
        assert not p2.exists()

    def test_scrum_691_legacy_tmp_is_deleted_even_when_v2_cache_exists(
        self, tmp_path
    ) -> None:
        """PR #597 review #3: leftover fixed-name v1 .tmp is always removed."""
        path = tmp_path / "rag_answers.json"
        legacy_tmp = tmp_path / "rag_answers.json.tmp"
        assert AnswerCache(path).store(
            SUGGESTED_QUESTIONS[0], VEC, ["a"], "qwen", good_answer()
        )

        # Case A: purge_legacy_answer_cache removes .tmp while keeping valid v2.
        legacy_tmp.write_text('{"entries": [{"key": "سارة منصور"}]}', encoding="utf-8")
        assert purge_legacy_answer_cache(path) is True
        assert not legacy_tmp.exists()
        assert path.exists()

        # Case B: AnswerCache(path) removes .tmp even when v2 exists.
        legacy_tmp.write_text('{"entries": [{"key": "سارة منصور"}]}', encoding="utf-8")
        reloaded = AnswerCache(path)
        assert not legacy_tmp.exists()
        assert len(reloaded) == 1

        # Case C: AnswerCache(path) removes .tmp even when main file is missing.
        orphan_path = tmp_path / "missing.json"
        orphan_tmp = tmp_path / "missing.json.tmp"
        orphan_tmp.write_text("partial v1", encoding="utf-8")
        assert len(AnswerCache(orphan_path)) == 0
        assert not orphan_tmp.exists()

    def test_scrum_691_future_version_file_is_ignored_without_deleting(
        self, tmp_path
    ) -> None:
        path = tmp_path / "rag_answers.json"
        future = {"version": CACHE_SCHEMA_VERSION + 1, "entries": []}
        path.write_text(json.dumps(future), encoding="utf-8")

        assert purge_legacy_answer_cache(path) is False
        cache = AnswerCache(path)
        assert len(cache) == 0
        assert path.exists()

    def test_scrum_691_v2_loader_scrubs_tampered_pii_and_unlisted_entries(
        self, tmp_path
    ) -> None:
        path = tmp_path / "rag_answers.json"
        allowed_q = SUGGESTED_QUESTIONS[0]
        allowed_hash = question_key_hash(allowed_q)
        pii_answer = GroundedAnswer(
            status=AnswerStatus.ANSWERED,
            claims=[
                GroundedClaim(
                    text="تواصل مع الأستاذ كريم على 01012345678.",
                    supported=True,
                    source_ids=["S1"],
                )
            ],
            citations=good_answer().citations,
            has_unsupported_claims=False,
        )
        payload = {
            "version": CACHE_SCHEMA_VERSION,
            "entries": [
                {
                    "key": "CANARY_RAW_KEY_LEAK",
                    "key_hash": allowed_hash,
                    "model": "qwen",
                    "source_ids": ["a"],
                    "embedding": VEC,
                    "answer": good_answer().model_dump(mode="json"),
                    "saved_at": 1_700_000_000,
                },
                {
                    "key_hash": question_key_hash("سؤال مستخدم غير مسموح"),
                    "model": "qwen",
                    "source_ids": ["a"],
                    "embedding": [0.42, 0.42, 0.42],
                    "answer": good_answer("CANARY_USER_TYPED_ANSWER").model_dump(
                        mode="json"
                    ),
                    "saved_at": 1_700_000_000,
                },
                {
                    "key_hash": allowed_hash,
                    "model": "qwen",
                    "source_ids": ["b"],
                    "embedding": VEC,
                    "answer": pii_answer.model_dump(mode="json"),
                    "saved_at": 1_700_000_000,
                },
                {
                    "key_hash": allowed_hash,
                    "model": "qwen",
                    "source_ids": ["c"],
                    "embedding": VEC,
                    "answer": {"broken": True},
                    "saved_at": 1_700_000_000,
                },
                {
                    "key_hash": allowed_hash,
                    "model": "qwen",
                    "source_ids": ["d"],
                    "embedding": VEC,
                    "answer": good_answer().model_dump(mode="json"),
                    "saved_at": "CANARY_SAVED_AT_PII",
                },
                {
                    "key_hash": allowed_hash,
                    "model": "qwen",
                    "source_ids": ["a"],
                    "embedding": VEC,
                    "answer": good_answer().model_dump(mode="json"),
                    "saved_at": 1_700_000_001,
                },
            ],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        cache = AnswerCache(path)
        assert len(cache) == 1
        assert cache.lookup(allowed_q, VEC, ["a"], "qwen") is not None

        rewritten = path.read_text(encoding="utf-8")
        for leaked in (
            "CANARY_RAW_KEY_LEAK",
            "CANARY_SAVED_AT_PII",
            "CANARY_USER_TYPED_ANSWER",
            "01012345678",
        ):
            assert leaked not in rewritten

    def test_scrum_691_warm_script_rejects_non_suggested_questions(
        self, tmp_path, monkeypatch
    ) -> None:
        from types import SimpleNamespace

        from scripts import warm_answer_cache

        monkeypatch.setattr(
            warm_answer_cache,
            "get_settings",
            lambda: SimpleNamespace(
                rag_answer_cache_path=str(tmp_path / "rag_answers.json"),
                rag_answer_cache_similarity=0.95,
            ),
        )
        with pytest.raises(SystemExit):
            asyncio.run(warm_answer_cache.warm(["سؤال مخصص خارج القائمة"]))

    def test_scrum_691_save_failure_cleans_temp_file_and_logs_type_only(
        self, tmp_path, monkeypatch, caplog
    ) -> None:
        import logging
        import os

        path = tmp_path / "rag_answers.json"
        cache = AnswerCache(path)

        def fail_replace(_src, _dst):
            raise OSError("CANARY_SECRET_PATH_DETAIL")

        monkeypatch.setattr(os, "replace", fail_replace)
        with caplog.at_level(logging.WARNING, logger="services.rag.answer_cache"):
            cache.store(SUGGESTED_QUESTIONS[0], VEC, ["a"], "qwen", good_answer())

        assert list(tmp_path.glob("*.tmp")) == []
        assert any("OSError" in r.getMessage() for r in caplog.records)
        assert all(
            "CANARY_SECRET_PATH_DETAIL" not in r.getMessage() for r in caplog.records
        )

    def test_pr597_failed_unlink_does_not_report_removal(
        self, tmp_path, monkeypatch, caplog
    ) -> None:
        """PR #597 Thread #7: failed unlink must return False and never log removed."""
        import logging
        from pathlib import Path

        legacy_path = tmp_path / "v1.json"
        legacy_path.write_text('{"entries": [{"key": "سارة منصور"}]}', encoding="utf-8")
        damaged_path = tmp_path / "damaged.json"
        damaged_path.write_text("{broken", encoding="utf-8")

        def fail_unlink(self_path: Path, missing_ok: bool = False) -> None:  # noqa: ARG001
            raise PermissionError("read-only folder")

        monkeypatch.setattr(Path, "unlink", fail_unlink)
        with caplog.at_level(logging.INFO, logger="services.rag.answer_cache"):
            assert purge_legacy_answer_cache(legacy_path) is False
            assert purge_legacy_answer_cache(damaged_path) is False
            assert len(AnswerCache(legacy_path)) == 0

        assert legacy_path.exists()
        assert damaged_path.exists()
        messages = [r.getMessage() for r in caplog.records]
        assert any("not removed" in m for m in messages)
        assert all("ignored and removed" not in m for m in messages)
        assert all("unreadable cache file removed" not in m for m in messages)

    def test_pr597_deeply_nested_json_does_not_crash_startup(self, tmp_path) -> None:
        """PR #597 Thread #8: RecursionError from corrupt nested JSON is handled."""
        bad_purge = tmp_path / "nested_purge.json"
        bad_purge.write_text("[" * 200_000, encoding="utf-8")
        assert purge_legacy_answer_cache(bad_purge) is True
        assert not bad_purge.exists()

        bad_load = tmp_path / "nested_load.json"
        bad_load.write_text("[" * 200_000, encoding="utf-8")
        cache = AnswerCache(bad_load)
        assert len(cache) == 0
        assert not bad_load.exists()

    @pytest.mark.parametrize(
        "claim_text",
        [
            "ولا يجوز فصله من العمل الموكل إليه.",
            "يثبت العامل حقه بأي طريق من طرق الإثبات.",
            "وعن طريق البريد المسجل",
        ],
    )
    def test_pr597_ordinary_legal_wording_in_starter_answers_is_cached(
        self, tmp_path, claim_text: str
    ) -> None:
        """PR #597 Thread #9: starter answers limit PII scanning to phone/ID/email."""
        path = tmp_path / "rag_answers.json"
        cache = AnswerCache(path)
        ans = good_answer(claim_text)
        assert cache.store(SUGGESTED_QUESTIONS[0], VEC, ["a"], "qwen", ans)
        assert len(cache) == 1
        assert len(AnswerCache(path)) == 1
        assert not contains_personal_data("هل يجوز الإخطار وعن طريق البريد المسجل؟")

    def test_pr597_national_id_in_answer_is_still_refused(self, tmp_path) -> None:
        """PR #597 Thread #9 companion: structured national ID stays blocked."""
        path = tmp_path / "rag_answers.json"
        cache = AnswerCache(path)
        ans = good_answer("الرقم القومي المسجل 29901011234567.")
        assert not cache.store(SUGGESTED_QUESTIONS[0], VEC, ["a"], "qwen", ans)
        assert len(cache) == 0
        assert not path.exists()

    @pytest.mark.parametrize(
        "question",
        [
            "أنا ليا كام يوم إجازة في السنة؟",
            "أنا ينفع صاحب الشغل يخصم من مرتبي؟",
            "أنا باخد كام يوم إجازة في السنة؟",
            "أنا سبت الشغل، ليا حق في إيه؟",
            "أنا مدرس بعقد سنة، ممكن أسيب الشغل؟",
        ],
    )
    def test_pr597_normal_ana_questions_hit_cache(
        self, tmp_path, question: str
    ) -> None:
        """PR #597 Thread #10: everyday أنا questions hit lookup cache while
        bare أنا self-intros stay refused by store() and contains_personal_data()."""
        path = tmp_path / "rag_answers.json"
        cache = AnswerCache(path)
        assert cache.store(SUGGESTED_QUESTIONS[1], VEC, ["a"], "qwen", good_answer())
        assert cache.lookup(question, VEC, ["a"], "qwen") is not None

        intro = "أنا سارة منصور، ليا كام يوم إجازة؟"
        assert contains_personal_data(intro)
        assert not contains_personal_data(intro, include_ana_intro=False)
        # Even if returned a generic starter answer on lookup, nothing is saved.
        cache.lookup(intro, VEC, ["a"], "qwen")
        raw_file = path.read_text(encoding="utf-8")
        for canary in ("سارة منصور", intro, question_key_hash(intro)):
            assert canary not in raw_file
            assert all(
                canary not in json.dumps(entry, ensure_ascii=False)
                for entry in cache._entries.values()
            )
        # Exercise store()'s own include_ana_intro=True guard (not shadowed by
        # the allow-list).
        intro_path = tmp_path / "intro_allowed.json"
        intro_cache = AnswerCache(intro_path, allowed_questions=[intro])
        assert not intro_cache.store(intro, VEC, ["a"], "qwen", good_answer())
        assert len(intro_cache) == 0
        assert not intro_path.exists()

    def test_pr597_huge_integer_embedding_does_not_crash_load_or_lookup(
        self, tmp_path
    ) -> None:
        """PR #597 Thread #13: huge integer in embedding skips bad entry cleanly
        and _cosine() fails closed on overflow/bool/NaN/Inf."""
        from services.rag.answer_cache import _cosine

        path = tmp_path / "huge_int.json"
        huge = 10**400
        payload = {
            "version": CACHE_SCHEMA_VERSION,
            "entries": [
                {
                    "key_hash": question_key_hash(SUGGESTED_QUESTIONS[0]),
                    "model": "qwen",
                    "source_ids": ["a"],
                    "embedding": [huge, 0.0, 0.0],
                    "answer": good_answer().model_dump(mode="json"),
                    "saved_at": 1_700_000_000,
                },
                {
                    "key_hash": question_key_hash(SUGGESTED_QUESTIONS[1]),
                    "model": "qwen",
                    "source_ids": ["b"],
                    "embedding": VEC,
                    "answer": good_answer().model_dump(mode="json"),
                    "saved_at": 1_700_000_001,
                },
            ],
        }
        path.write_text(json.dumps(payload), encoding="utf-8")

        cache = AnswerCache(path)
        assert len(cache) == 1
        assert cache.lookup(SUGGESTED_QUESTIONS[1], VEC, ["b"], "qwen") is not None
        # Different question hash + matching source_ids=["b"] forces _cosine().
        assert (
            cache.lookup(SUGGESTED_QUESTIONS[0], [huge, 0.0, 0.0], ["b"], "qwen")
            is None
        )
        assert not cache.store(
            SUGGESTED_QUESTIONS[0], [huge, 0.0, 0.0], ["a"], "qwen", good_answer()
        )
        for bad in (
            [huge, 0.0, 0.0],
            [10**200, 0.0, 0.0],
            [1e200, 0.0, 0.0],
            [1e308, 0.0, 0.0],
            [float("nan"), 0.0, 0.0],
            [float("inf"), 0.0, 0.0],
            [True, 0.0, 0.0],
        ):
            assert _cosine(bad, bad if isinstance(bad[0], int) else VEC) == -1.0

    @pytest.mark.parametrize("bad_path", [".", "/"])
    def test_pr597_path_without_filename_does_not_crash_startup(
        self, bad_path: str, caplog
    ) -> None:
        """PR #597 Thread #14: cache path '.' or '/' never raises ValueError."""
        import logging

        with caplog.at_level(logging.WARNING, logger="services.rag.answer_cache"):
            assert purge_legacy_answer_cache(bad_path) is False
            cache = AnswerCache(bad_path)
        assert len(cache) == 0
        assert any("ValueError" in r.getMessage() for r in caplog.records)

    def test_pr597_remove_legacy_tmp_permission_error_logs_type_only(
        self, tmp_path, monkeypatch, caplog
    ) -> None:
        """PR #597 Thread #14 companion: PermissionError never leaks secret path."""
        import logging
        from pathlib import Path

        from services.rag.answer_cache import _remove_legacy_tmp

        secret_path = tmp_path / "CANARY_SECRET_DIR" / "rag_answers.json"

        def denied(_self) -> bool:
            raise PermissionError(str(secret_path))

        monkeypatch.setattr(Path, "exists", denied)
        with caplog.at_level(logging.WARNING, logger="services.rag.answer_cache"):
            assert _remove_legacy_tmp(secret_path) is False
            assert purge_legacy_answer_cache(secret_path) is False
        assert any("PermissionError" in r.getMessage() for r in caplog.records)
        assert "CANARY_SECRET_DIR" not in caplog.text

    @pytest.mark.parametrize(
        "unrecognized",
        [
            {"version": "1", "entries": [{"key": "raw"}]},
            {"version": 1.0, "entries": [{"key": "raw"}]},
            {"version": 2.0, "entries": []},
            {"version": True, "entries": [{"key": "raw"}]},
            {"version": None, "entries": []},
            {"foo": "bar"},
            {"version": "2", "entries": []},
            {"version": "3", "entries": []},
            [],
            "raw text",
            None,
        ],
    )
    def test_pr597_unrecognized_or_non_int_version_files_are_purged(
        self, tmp_path, unrecognized
    ) -> None:
        """PR #597 Thread #15: only exact integer version >= current is kept on disk."""
        raw = json.dumps(unrecognized, ensure_ascii=False)
        p_purge = tmp_path / "purge_unrecognized.json"
        p_purge.write_text(raw, encoding="utf-8")
        assert purge_legacy_answer_cache(p_purge) is True
        assert not p_purge.exists()

        p_load = tmp_path / "load_unrecognized.json"
        p_load.write_text(raw, encoding="utf-8")
        assert len(AnswerCache(p_load)) == 0
        assert not p_load.exists()

    def test_pr597_purge_preserves_valid_v2_and_v3_files(self, tmp_path) -> None:
        """PR #597 Thread #15 companion: valid v2 and v3 files stay untouched."""
        for version in (CACHE_SCHEMA_VERSION, CACHE_SCHEMA_VERSION + 1):
            path = tmp_path / f"v{version}.json"
            original = json.dumps({"version": version, "entries": []})
            path.write_text(original, encoding="utf-8")
            assert purge_legacy_answer_cache(path) is False
            assert path.read_text(encoding="utf-8") == original

    def test_pr597_newer_schema_version_is_never_overwritten(self, tmp_path) -> None:
        """PR #597 Thread #12: unsupported newer schema sets path=None (memory-only)."""
        path = tmp_path / "future.json"
        original = json.dumps({"version": 3, "entries": []}, ensure_ascii=False)
        path.write_text(original, encoding="utf-8")

        cache = AnswerCache(path)
        assert len(cache) == 0
        assert cache.path is None
        assert cache.store(SUGGESTED_QUESTIONS[0], VEC, ["a"], "qwen", good_answer())
        assert len(cache) == 1
        assert path.read_text(encoding="utf-8") == original

    def test_pr597_suggested_questions_match_frontend_types(self) -> None:
        """Manal's non-blocking note: keep SUGGESTED_QUESTIONS synced with types.ts."""
        import re
        from pathlib import Path

        ts_path = (
            Path(__file__).resolve().parents[2]
            / "frontend"
            / "src"
            / "lib"
            / "chat"
            / "types.ts"
        )
        ts_text = ts_path.read_text(encoding="utf-8")
        block = ts_text.split("export const SUGGESTED_QUESTIONS", 1)[1]
        frontend_questions = tuple(re.findall(r'question:\s*"([^"]+)"', block))
        assert frontend_questions == SUGGESTED_QUESTIONS


@pytest.mark.anyio
class TestScrum691ClientAndGuestChatCache:
    """SCRUM-691: client and guest chats (sync + stream + clarified) cache only
    fixed suggested questions and never cache PII or arbitrary user questions."""

    async def _run_chat_pair(self, tmp_path, *, is_guest: bool, streaming: bool):
        from unittest.mock import Mock, patch

        from services.rag import chat as chat_svc
        from services.rag.chat import RagSettings, ask, ask_stream
        from sqlalchemy.orm import Session

        cache_path = tmp_path / f"{'guest' if is_guest else 'client'}.json"
        cache = AnswerCache(cache_path)
        rag = RagSettings(top_k=2, max_distance=None, min_score=0.0, max_claims=4)
        starter_q = SUGGESTED_QUESTIONS[0]
        user_typed_q = "هل يحق لصاحب العمل خصم يومين عند التأخير؟"
        pii_same_vec_q = (
            "أنا محمود سعيد ورقمي 01012345678 وبريدي karim.adel@example.com. "
            "ورقمي القومي 29901011234567، ما مهلة الإخطار؟"
        )
        pii_distinct_vec_q = "اسمي سارة منصور ورقمي 01234567890، ليا حق في إيه؟"
        starter_vec = _unit_vec(0, 0.777777)
        typed_vec = _unit_vec(1, 0.333333)
        pii_vec = _unit_vec(2, 0.555555)
        embedder = MappedEmbedder(
            {
                starter_q: starter_vec,
                user_typed_q: typed_vec,
                # Cosine similarity 1.0 with starter_q proves lookup() skipped
                # this question solely because of PII, not low similarity.
                pii_same_vec_q: starter_vec,
                pii_distinct_vec_q: pii_vec,
            },
            default=typed_vec,
        )
        provider = MockLLMProvider(
            response_sequence=[
                answer_json(("مهلة الإخطار شهران.", ["S1"])),
                answer_json(("رد مخصص لسؤال المستخدم الحر فقط.", ["S1"])),
                answer_json(("رد خاص بسؤال البيانات الشخصية.", ["S1"])),
                answer_json(("رد خاص بسؤال البيانات الشخصية الثاني.", ["S1"])),
            ]
        )
        owner = (
            {"guest_session_id": uuid.uuid4()}
            if is_guest
            else {"user_id": uuid.uuid4()}
        )

        async def call_once(question: str) -> None:
            db = Mock(spec=Session)
            if streaming:
                events = [
                    ev
                    async for ev in ask_stream(
                        db,
                        conversation=None,
                        question=question,
                        embedder=embedder,
                        provider=provider,
                        rag=rag,
                        cache=cache,
                        **owner,
                    )
                ]
                assert events[-1]["type"] == "reply"
                assert events[-1]["reply"]["kind"] == "answered"
            else:
                _, reply = await ask(
                    db,
                    conversation=None,
                    question=question,
                    embedder=embedder,
                    provider=provider,
                    rag=rag,
                    cache=cache,
                    **owner,
                )
                assert reply.kind.value == "answered"

        with patch.object(chat_svc, "PgVectorRetriever", lambda _db: Retriever()):
            # 1. Fixed starter question populates cache and hits on repeat.
            await call_once(starter_q)
            assert len(provider.recorded_calls) == 1
            assert len(cache) == 1

            await call_once(starter_q)
            assert len(provider.recorded_calls) == 1  # cache hit

            # 2. Arbitrary user-typed question is answered but never cached.
            await call_once(user_typed_q)
            assert len(provider.recorded_calls) == 2
            assert len(cache) == 1

            # 3. PII question with identical embedding (cosine=1.0) skips lookup
            # (hits provider) and never enters cache.
            await call_once(pii_same_vec_q)
            assert len(provider.recorded_calls) == 3
            assert len(cache) == 1

            # 4. PII question with distinct embedding never writes its vector.
            await call_once(pii_distinct_vec_q)
            assert len(provider.recorded_calls) == 4
            assert len(cache) == 1

        disk = cache_path.read_text(encoding="utf-8")
        disk_entries = json.loads(disk)["entries"]
        assert len(disk_entries) == 1
        assert disk_entries[0]["key_hash"] == question_key_hash(starter_q)
        assert disk_entries[0]["embedding"] == starter_vec
        assert list(cache._entries.values())[0]["embedding"] == starter_vec

        for canary in (
            "محمود سعيد",
            "سارة منصور",
            "01012345678",
            "01234567890",
            "karim.adel@example.com",
            "29901011234567",
            "0.333333",
            "0.555555",
            "رد مخصص لسؤال المستخدم الحر فقط",
            "رد خاص بسؤال البيانات الشخصية",
            "رد خاص بسؤال البيانات الشخصية الثاني",
            starter_q,
            user_typed_q,
            question_key_hash(user_typed_q),
            question_key_hash(pii_same_vec_q),
            question_key_hash(pii_distinct_vec_q),
        ):
            assert canary not in disk
            assert all(
                canary not in json.dumps(entry, ensure_ascii=False)
                for entry in cache._entries.values()
            )

    @pytest.mark.parametrize("streaming", [False, True])
    async def test_scrum_691_client_chat_never_caches_pii(
        self, tmp_path, streaming: bool
    ) -> None:
        await self._run_chat_pair(tmp_path, is_guest=False, streaming=streaming)

    @pytest.mark.parametrize("streaming", [False, True])
    async def test_scrum_691_guest_chat_never_caches_pii(
        self, tmp_path, streaming: bool
    ) -> None:
        await self._run_chat_pair(tmp_path, is_guest=True, streaming=streaming)

    async def test_scrum_691_clarified_question_with_prior_pii_is_not_cached(
        self, tmp_path
    ) -> None:
        from unittest.mock import Mock, patch

        from services.rag import chat as chat_svc
        from services.rag.chat import RagSettings, ask
        from sqlalchemy.orm import Session

        from app.db.models import Conversation, Message

        cache_path = tmp_path / "clarified.json"
        cache = AnswerCache(cache_path)
        rag = RagSettings(top_k=2, max_distance=None, min_score=0.0, max_claims=4)
        conv = Conversation(id=uuid.uuid4(), user_id=uuid.uuid4(), type="qa")
        db = Mock(spec=Session)
        # Prior turn asked a question containing PII, assistant asked a clarification.
        db.scalars.return_value = [
            Message(
                conversation_id=conv.id,
                sender="assistant",
                content="هل تقصد عقد محدد أم غير محدد المدة؟",
                citations=[],
            ),
            Message(
                conversation_id=conv.id,
                sender="user",
                content="اسمي كريم عادل ورقمي 01012345678، اتفصلت امبارح",
                citations=[],
            ),
        ]
        provider = MockLLMProvider(
            response_sequence=[answer_json(("مهلة الإخطار شهران.", ["S1"]))]
        )
        with patch.object(chat_svc, "PgVectorRetriever", lambda _db: Retriever()):
            _, reply = await ask(
                db,
                user_id=conv.user_id,
                conversation=conv,
                question="عقد غير محدد المدة",
                embedder=Embedder(),
                provider=provider,
                rag=rag,
                cache=cache,
            )
        assert reply.kind.value == "answered"
        assert len(cache) == 0
        assert not cache_path.exists()


@pytest.mark.parametrize("route_kind", ["client", "guest"])
@pytest.mark.parametrize("streaming", [False, True])
def test_scrum_691_client_and_guest_http_endpoints_skip_pii_cache(
    tmp_path, route_kind: str, streaming: bool
) -> None:
    """SCRUM-691: /client/chat[/stream] and /guest/chat[/stream] cache only
    fixed suggested questions while never storing arbitrary or PII questions."""
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    from fastapi.testclient import TestClient
    from services.rag import chat as chat_svc
    from sqlalchemy.orm import Session

    from app.auth.dependencies import get_current_user
    from app.client.router import get_answer_cache, get_chat_embedder, get_chat_provider
    from app.core.config import get_settings
    from app.credits.charging import QuestionCharge, get_question_charge
    from app.db.models import GuestSession, User
    from app.db.session import get_db
    from app.guest.dependencies import require_guest_notice
    from app.guest.quota import get_guest_question_charge
    from app.legal.dependencies import require_consent
    from app.main import app

    cache_path = tmp_path / f"{route_kind}_{'stream' if streaming else 'sync'}.json"
    cache = AnswerCache(cache_path)
    provider = MockLLMProvider(
        response_sequence=[
            answer_json(("مهلة الإخطار شهران.", ["S1"])),
            answer_json(("رد مخصص لنقطة الاتصال الحرة.", ["S1"])),
            answer_json(("رد خاص بالبيانات الشخصية في المسار.", ["S1"])),
            answer_json(("رد خاص بالبيانات الشخصية الثاني في المسار.", ["S1"])),
        ]
    )
    client_user = User(
        id=uuid.uuid4(),
        email="client@example.com",
        password_hash="x",
        role="client",
    )
    guest_session = GuestSession(
        id=uuid.uuid4(),
        token_hash="h",
        device_hash="d",
    )
    deterministic_settings = SimpleNamespace(
        rag_chat_top_k=2,
        rag_max_distance=None,
        retrieval_min_score=0.0,
        rag_repair_answers=True,
        rag_chat_max_claims=4,
        rag_chat_source_chars=None,
    )

    starter_q = SUGGESTED_QUESTIONS[0]
    typed_q = "هل يحق للعامل استبدال رصيد الإجازات بنقد؟"
    pii_same_vec_q = (
        "أنا سارة منصور، هاتفي 01122334455، رقمي القومي 29805051234567، "
        "ما مهلة الإخطار؟"
    )
    pii_distinct_vec_q = "اسمي طارق حسن، بريدي tarek.hassan@example.com، حقي إيه؟"
    starter_vec = _unit_vec(0, 0.888888)
    typed_vec = _unit_vec(1, 0.222222)
    pii_vec = _unit_vec(2, 0.444444)
    embedder = MappedEmbedder(
        {
            starter_q: starter_vec,
            typed_q: typed_vec,
            pii_same_vec_q: starter_vec,
            pii_distinct_vec_q: pii_vec,
        },
        default=typed_vec,
    )
    canaries = (
        "سارة منصور",
        "طارق حسن",
        "01122334455",
        "29805051234567",
        "tarek.hassan@example.com",
        "0.222222",
        "0.444444",
        "رد مخصص لنقطة الاتصال الحرة",
        "رد خاص بالبيانات الشخصية في المسار",
        "رد خاص بالبيانات الشخصية الثاني في المسار",
        starter_q,
        typed_q,
        question_key_hash(typed_q),
        question_key_hash(pii_same_vec_q),
        question_key_hash(pii_distinct_vec_q),
    )
    endpoint = f"/{route_kind}/chat{'/stream' if streaming else ''}"

    def parse_reply_kind(response) -> str:
        assert response.status_code == 200
        if streaming:
            events = [json.loads(line) for line in response.text.splitlines() if line]
            assert events[-1]["type"] == "reply"
            return events[-1]["reply"]["kind"]
        return response.json()["reply"]["kind"]

    saved_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: Mock(spec=Session)
    app.dependency_overrides[get_current_user] = lambda: client_user
    app.dependency_overrides[require_consent] = lambda: None
    app.dependency_overrides[require_guest_notice] = lambda: guest_session
    app.dependency_overrides[get_settings] = lambda: deterministic_settings
    app.dependency_overrides[get_chat_provider] = lambda: provider
    # The DB is a Mock here: charge nothing (SCRUM-542 credits are tested elsewhere).
    for charge in (get_question_charge, get_guest_question_charge):
        app.dependency_overrides[charge] = lambda: QuestionCharge(None, None, "")
    app.dependency_overrides[get_chat_embedder] = lambda: embedder
    app.dependency_overrides[get_answer_cache] = lambda: cache
    try:
        with (
            patch.object(chat_svc, "PgVectorRetriever", lambda _db: Retriever()),
            patch("app.client.router.check_budget", lambda **_kw: None),
            patch("app.guest.router.check_budget", lambda **_kw: None),
            patch("app.client.router.bind_usage", lambda p, **_kw: p),
            patch("app.guest.router.bind_usage", lambda p, **_kw: p),
        ):
            http = TestClient(app)
            try:
                # 1. Fixed starter question caches and hits on repeat.
                assert (
                    parse_reply_kind(http.post(endpoint, json={"question": starter_q}))
                    == "answered"
                )
                assert len(provider.recorded_calls) == 1
                assert len(cache) == 1

                assert (
                    parse_reply_kind(http.post(endpoint, json={"question": starter_q}))
                    == "answered"
                )
                assert len(provider.recorded_calls) == 1  # cache hit

                # 2. Arbitrary user-typed question never enters cache.
                assert (
                    parse_reply_kind(http.post(endpoint, json={"question": typed_q}))
                    == "answered"
                )
                assert len(provider.recorded_calls) == 2
                assert len(cache) == 1

                # 3. PII question with cosine=1.0 vector skips lookup and is
                # never cached.
                assert (
                    parse_reply_kind(
                        http.post(endpoint, json={"question": pii_same_vec_q})
                    )
                    == "answered"
                )
                assert len(provider.recorded_calls) == 3
                assert len(cache) == 1

                # 4. PII question with distinct embedding never stores its vector.
                assert (
                    parse_reply_kind(
                        http.post(endpoint, json={"question": pii_distinct_vec_q})
                    )
                    == "answered"
                )
                assert len(provider.recorded_calls) == 4
                assert len(cache) == 1
            finally:
                http.close()
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)

    disk = cache_path.read_text(encoding="utf-8")
    disk_entries = json.loads(disk)["entries"]
    assert len(disk_entries) == 1
    assert disk_entries[0]["key_hash"] == question_key_hash(starter_q)
    assert disk_entries[0]["embedding"] == starter_vec
    assert list(cache._entries.values())[0]["embedding"] == starter_vec
    for canary in canaries:
        assert canary not in disk
        assert all(
            canary not in json.dumps(entry, ensure_ascii=False)
            for entry in cache._entries.values()
        )
