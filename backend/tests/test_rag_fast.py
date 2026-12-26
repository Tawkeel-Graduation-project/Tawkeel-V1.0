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


# --- answer cache PII protection (SCRUM-691) -------------------------------------


class TestAnswerCachePiiProtection:
    """SCRUM-691: personal details never enter memory or disk cache."""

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
            ("أنا موظف واسمي سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("فاسمي أحمد علي، ما مهلة الإخطار؟", "أحمد علي"),
            ("اسمي/سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("اسمي\u200b سارة منصور، ما مهلة الإخطار؟", "سارة منصور"),
            ("اسمي د. كريم عادل، ما مهلة الإخطار؟", "كريم عادل"),
            ("الاسم: كريم عادل، ما مهلة الإخطار؟", "كريم عادل"),
            ("My name is Youssef Nabil, what is the notice period?", "Youssef Nabil"),
            ("My name's Youssef Nabil, what is the notice period?", "Youssef Nabil"),
            ("My name is A. Mansour, what is the notice period?", "Mansour"),
            ("رقمي 01012345678، ما مهلة الإخطار؟", "01012345678"),
            ("رقمي 010\u200e12345678، ما مهلة الإخطار؟", "12345678"),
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

        # Store a clean question first with the same embedding to prove PII
        # questions do not even read from the cache.
        assert cache.store("ما مهلة الإخطار؟", VEC, ["a"], "qwen", good_answer())
        assert len(cache) == 1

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
        from scripts.warm_answer_cache import SUGGESTED_QUESTIONS

        for q in SUGGESTED_QUESTIONS:
            assert not contains_personal_data(q), q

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
        assert not cache.store("ما مهلة الإخطار؟", VEC, ["a"], "qwen", pii_answer)
        assert len(cache) == 0
        assert not path.exists()

    def test_scrum_691_citation_containing_pii_is_never_cached(self, tmp_path) -> None:
        path = tmp_path / "rag_answers.json"
        cache = AnswerCache(path)
        base_cit = good_answer().citations[0]
        pii_citation = base_cit.model_copy(
            update={"excerpt": "بشأن السيد كريم عادل، هاتف 01012345678"}
        )
        pii_answer = GroundedAnswer(
            status=AnswerStatus.ANSWERED,
            claims=good_answer().claims,
            citations=[pii_citation],
            has_unsupported_claims=False,
        )
        assert not cache.store("ما مهلة الإخطار؟", VEC, ["a"], "qwen", pii_answer)
        assert len(cache) == 0
        assert not path.exists()

    def test_scrum_691_non_finite_or_empty_embedding_is_refused(self, tmp_path) -> None:
        path = tmp_path / "rag_answers.json"
        cache = AnswerCache(path)
        assert not cache.store("ما مهلة الإخطار؟", [], ["a"], "qwen", good_answer())
        assert not cache.store(
            "ما مهلة الإخطار؟", [float("nan"), 0.0], ["a"], "qwen", good_answer()
        )
        assert len(cache) == 0
        assert not path.exists()

    def test_scrum_691_clean_entries_store_hash_not_raw_question_text(
        self, tmp_path
    ) -> None:
        import os

        path = tmp_path / "rag_answers.json"
        raw_question = "ما مهلة الإخطار في قانون العمل؟"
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

    def test_scrum_691_v2_loader_scrubs_tampered_and_pii_entries_from_disk(
        self, tmp_path
    ) -> None:
        path = tmp_path / "rag_answers.json"
        clean_hash = question_key_hash("ما مهلة الإخطار؟")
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
                    "key_hash": clean_hash,
                    "model": "qwen",
                    "source_ids": ["a"],
                    "embedding": VEC,
                    "answer": good_answer().model_dump(mode="json"),
                    "saved_at": 1_700_000_000,
                },
                {
                    "key_hash": question_key_hash("سؤال آخر"),
                    "model": "qwen",
                    "source_ids": ["a"],
                    "embedding": VEC,
                    "answer": pii_answer.model_dump(mode="json"),
                    "saved_at": 1_700_000_000,
                },
                {
                    "key_hash": question_key_hash("سؤال تالف"),
                    "model": "qwen",
                    "source_ids": ["a"],
                    "embedding": VEC,
                    "answer": {"broken": True},
                    "saved_at": 1_700_000_000,
                },
                {
                    "key_hash": question_key_hash("سؤال وقت مزيف"),
                    "model": "qwen",
                    "source_ids": ["a"],
                    "embedding": VEC,
                    "answer": good_answer().model_dump(mode="json"),
                    "saved_at": "CANARY_SAVED_AT_PII",
                },
                {
                    "key_hash": clean_hash,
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
        assert cache.lookup("ما مهلة الإخطار؟", VEC, ["a"], "qwen") is not None

        rewritten = path.read_text(encoding="utf-8")
        for leaked in ("CANARY_RAW_KEY_LEAK", "CANARY_SAVED_AT_PII", "01012345678"):
            assert leaked not in rewritten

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
            cache.store("ما مهلة الإخطار؟", VEC, ["a"], "qwen", good_answer())

        assert list(tmp_path.glob("*.tmp")) == []
        assert any("OSError" in r.getMessage() for r in caplog.records)
        assert all(
            "CANARY_SECRET_PATH_DETAIL" not in r.getMessage() for r in caplog.records
        )


@pytest.mark.anyio
class TestScrum691ClientAndGuestChatCache:
    """SCRUM-691: client and guest chats (sync + stream + clarified) never cache PII."""

    async def _run_chat_pair(self, tmp_path, *, is_guest: bool, streaming: bool):
        from unittest.mock import Mock, patch

        from services.rag import chat as chat_svc
        from services.rag.chat import RagSettings, ask, ask_stream
        from sqlalchemy.orm import Session

        cache_path = tmp_path / f"{'guest' if is_guest else 'client'}.json"
        cache = AnswerCache(cache_path)
        rag = RagSettings(top_k=2, max_distance=None, min_score=0.0, max_claims=4)
        clean_q = "ما مهلة الإخطار؟"
        pii_q = (
            "اسمي كريم عادل ورقمي 01012345678 وبريدي karim.adel@example.com. "
            "ورقمي القومي 29901011234567، ما مهلة الإخطار؟"
        )
        provider = MockLLMProvider(
            response_sequence=[
                answer_json(("مهلة الإخطار شهران.", ["S1"])),
                answer_json(("مهلة الإخطار شهران.", ["S1"])),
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
                        embedder=Embedder(),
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
                    embedder=Embedder(),
                    provider=provider,
                    rag=rag,
                    cache=cache,
                    **owner,
                )
                assert reply.kind.value == "answered"

        with patch.object(chat_svc, "PgVectorRetriever", lambda _db: Retriever()):
            # 1. Clean question populates cache and serves a cache hit on repeat.
            await call_once(clean_q)
            assert len(provider.recorded_calls) == 1
            assert len(cache) == 1

            await call_once(clean_q)
            assert len(provider.recorded_calls) == 1  # cache hit

            # 2. PII question skips lookup (hits provider) and never enters cache.
            await call_once(pii_q)
            assert len(provider.recorded_calls) == 2
            assert len(cache) == 1

        disk = cache_path.read_text(encoding="utf-8")
        for canary in (
            "كريم عادل",
            "01012345678",
            "karim.adel@example.com",
            "29901011234567",
            clean_q,
            question_key_hash(pii_q),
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
    """SCRUM-691: /client/chat[/stream] and /guest/chat[/stream] cache clean
    questions while bypassing cache lookup and storage for PII questions."""
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    from fastapi.testclient import TestClient
    from services.rag import chat as chat_svc
    from sqlalchemy.orm import Session

    from app.auth.dependencies import get_current_user
    from app.client.router import get_answer_cache, get_chat_embedder, get_chat_provider
    from app.core.config import get_settings
    from app.db.models import GuestSession, User
    from app.db.session import get_db
    from app.guest.quota import enforce_guest_question_quota
    from app.legal.dependencies import require_consent
    from app.main import app

    cache_path = tmp_path / f"{route_kind}_{'stream' if streaming else 'sync'}.json"
    cache = AnswerCache(cache_path)
    provider = MockLLMProvider(
        response_sequence=[
            answer_json(("مهلة الإخطار شهران.", ["S1"])),
            answer_json(("مهلة الإخطار شهران.", ["S1"])),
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

    clean_q = "ما مهلة الإخطار؟"
    pii_q = (
        "الأستاذ طارق حسن، هاتفي 01122334455، رقمي القومي 29805051234567، "
        "ما مهلة الإخطار؟"
    )
    canaries = ("طارق حسن", "01122334455", "29805051234567", question_key_hash(pii_q))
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
    app.dependency_overrides[enforce_guest_question_quota] = lambda: guest_session
    app.dependency_overrides[get_settings] = lambda: deterministic_settings
    app.dependency_overrides[get_chat_provider] = lambda: provider
    app.dependency_overrides[get_chat_embedder] = lambda: Embedder()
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
                # 1. Clean question caches and hits on repeat.
                assert (
                    parse_reply_kind(http.post(endpoint, json={"question": clean_q}))
                    == "answered"
                )
                assert len(provider.recorded_calls) == 1
                assert len(cache) == 1

                assert (
                    parse_reply_kind(http.post(endpoint, json={"question": clean_q}))
                    == "answered"
                )
                assert len(provider.recorded_calls) == 1  # cache hit

                # 2. PII question bypasses lookup (calls provider) and is not cached.
                assert (
                    parse_reply_kind(http.post(endpoint, json={"question": pii_q}))
                    == "answered"
                )
                assert len(provider.recorded_calls) == 2
                assert len(cache) == 1
            finally:
                http.close()
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)

    disk = cache_path.read_text(encoding="utf-8")
    assert clean_q not in disk
    for canary in canaries:
        assert canary not in disk
        assert all(
            canary not in json.dumps(entry, ensure_ascii=False)
            for entry in cache._entries.values()
        )
