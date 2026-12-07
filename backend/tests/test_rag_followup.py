"""Follow-ups are rewritten with the conversation before retrieval (SCRUM-573)."""

import asyncio
import uuid
from unittest.mock import Mock, patch

import pytest
from services.llm.providers.mock import MockLLMProvider
from services.rag import chat as chat_svc
from services.rag.chat import RagSettings, ask, ask_stream, conversation_history
from services.rag.followup import (
    MAX_REWRITE_CHARS,
    RewriteMethod,
    Turn,
    build_rewrite_messages,
    clean_rewrite,
    joined_query,
    looks_like_followup,
    rewrite_followup,
)
from services.rag.presenter import MESSAGES_AR, AssistantReply, ReplyClaim, ReplyKind
from sqlalchemy.orm import Session

from app.db.models import Conversation, Message

EARLIER = "هل لازم عقد العمل يكون مكتوب؟"
EARLIER_ANSWER = "يجب أن يكون عقد العمل مكتوباً باللغة العربية من ثلاث نسخ."
FOLLOWUP = "وإذا كان العقد شفهي؟"
REWRITE = "ما حكم عقد العمل إذا كان شفهي وغير مكتوب؟"
HISTORY = [Turn("user", EARLIER), Turn("assistant", EARLIER_ANSWER)]


# --- which messages are follow-ups ---------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        FOLLOWUP,  # the ticket's example
        "ولو استقلت أنا؟",
        "والتعويض؟",
        "طب ولو صاحب العمل رفض يديني شهادة خبرة بعد ما أمشي؟",
        "طيب وبالنسبة للإجازات اللي ما أخدتهاش طول السنة دي كلها هتتحسب إزاي؟",
        "بالنسبة للمكافأة بقى بتتحسب على أساس آخر مرتب ولا المرتب الأساسي؟",
        "ماذا لو كان العامل تحت الاختبار وقت الفصل من العمل؟",
        "في الحالة دي أقدر أرفع قضية على الشركة؟",
        "لو حصل كده أعمل إيه بالظبط مع الشركة؟",
        "وهل نفس الكلام ينطبق على عقود العمل المؤقتة كمان ولا لأ؟",
        "مدة الاختبار كام؟",  # short: leans on the topic so far
    ],
)
def test_follow_ups_are_detected(question: str) -> None:
    assert looks_like_followup(question)


@pytest.mark.parametrize(
    "question",
    [
        # Long questions from the retrieval set carry their own topic, even
        # with «ذلك» or «لو» inside them.
        (
            "أنا شغال تحت الاختبار وصاحب العمل مشاني بعد شهرين، "
            "هل يحق له ذلك وهل أستحق تعويض؟"
        ),
        (
            "الشركة رافضة تديني نسخة من عقد العمل وموقعناش غير على نسخة "
            "واحدة مع الإدارة، إيه موقفي القانوني؟"
        ),
        (
            "لو اتفصلت من الشغل من غير إنذار ومن غير ما ياخدوا رأي أي حد "
            "أعمل إيه وأطالب بإيه بالظبط؟"
        ),
        # Words that start with و as a root letter are not a conjunction.
        "وصلني إنذار من الشركة إن عقدي هيخلص الشهر الجاي ومش هيجددوه، هل ده قانوني؟",
        "والدي كان شغال في مصنع ومات في حادثة أثناء الشغل، إيه حقوق الورثة من الشركة؟",
        "وظيفتي في الشركة اتلغت فجأة ومديري قالي إن مفيش مكان ليا، هل يحق لهم ده؟",
    ],
)
def test_standalone_questions_are_left_alone(question: str) -> None:
    assert not looks_like_followup(question)


def test_empty_text_is_not_a_follow_up() -> None:
    assert not looks_like_followup("   ؟؟ ")


# --- the model's rewrite ----------------------------------------------------------


def test_prompt_holds_the_earlier_exchange_and_the_follow_up() -> None:
    system, user = build_rewrite_messages(FOLLOWUP, HISTORY)
    assert "لا تجب" in system.content
    assert f"السائل: {EARLIER}" in user.content
    assert f"المساعد: {EARLIER_ANSWER}" in user.content
    assert user.content.rstrip().endswith("السؤال المستقل:")
    assert FOLLOWUP in user.content


def test_long_earlier_answers_are_cut_in_the_prompt() -> None:
    history = [Turn("user", EARLIER), Turn("assistant", "أ" * 2000)]
    _, user = build_rewrite_messages(FOLLOWUP, history)
    assert "أ" * 401 not in user.content


@pytest.mark.parametrize(
    "raw",
    [
        REWRITE,
        f"السؤال المستقل: {REWRITE}",
        f"«{REWRITE}»",
        f'"{REWRITE}"\nهذا السؤال يجمع الموضوعين.',
    ],
)
def test_clean_rewrite_keeps_one_question(raw: str) -> None:
    assert clean_rewrite(raw, FOLLOWUP, HISTORY) == REWRITE


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   \n ",
        "What about an oral contract?",  # no Arabic
        '{"question": "ما حكم العقد الشفهي؟"}',  # JSON, not a question
        "ع" * (MAX_REWRITE_CHARS + 1),  # an answer or an essay
        "ما هي مدة الإخطار قبل إنهاء الخدمة؟",  # dropped what was asked now
    ],
)
def test_clean_rewrite_rejects_unusable_output(raw: str) -> None:
    assert clean_rewrite(raw, FOLLOWUP, HISTORY) is None


def test_joined_query_puts_the_earlier_question_first() -> None:
    assert joined_query(FOLLOWUP, HISTORY, 2000) == f"{EARLIER} {FOLLOWUP}"
    assert joined_query(FOLLOWUP, [], 2000) == FOLLOWUP
    # Kept under the question limit by trimming the earlier question.
    long_history = [Turn("user", "س" * 3000)]
    joined = joined_query(FOLLOWUP, long_history, 2000)
    assert len(joined) <= 2000 and joined.endswith(FOLLOWUP)


@pytest.mark.anyio
class TestRewriteFollowup:
    async def _rewrite(self, question, history, provider, timeout=5.0):
        return await rewrite_followup(
            question,
            history,
            provider=provider,
            timeout_seconds=timeout,
            max_chars=2000,
        )

    async def test_follow_up_gets_the_models_standalone_question(self) -> None:
        provider = MockLLMProvider(response_sequence=[REWRITE])
        result = await self._rewrite(FOLLOWUP, HISTORY, provider)
        assert (result.query, result.method) == (REWRITE, RewriteMethod.MODEL)
        (params,) = provider.recorded_parameters
        assert params.temperature == 0.0 and params.max_tokens

    async def test_no_earlier_question_means_no_model_call(self) -> None:
        provider = MockLLMProvider()
        result = await self._rewrite(FOLLOWUP, [], provider)
        assert (result.query, result.method) == (FOLLOWUP, RewriteMethod.STANDALONE)
        assert provider.recorded_calls == []

    async def test_standalone_question_means_no_model_call(self) -> None:
        provider = MockLLMProvider()
        question = (
            "أنا شغال تحت الاختبار وصاحب العمل مشاني بعد شهرين، "
            "هل يحق له ذلك وهل أستحق تعويض؟"
        )
        result = await self._rewrite(question, HISTORY, provider)
        assert result.method == RewriteMethod.STANDALONE
        assert result.query == question
        assert provider.recorded_calls == []

    async def test_provider_error_falls_back_to_the_joined_query(self) -> None:
        provider = MockLLMProvider(should_fail=True)
        result = await self._rewrite(FOLLOWUP, HISTORY, provider)
        assert result.method == RewriteMethod.JOINED
        assert result.query == f"{EARLIER} {FOLLOWUP}"

    async def test_unusable_output_falls_back_to_the_joined_query(self) -> None:
        provider = MockLLMProvider(response_sequence=["ع" * 500])
        result = await self._rewrite(FOLLOWUP, HISTORY, provider)
        assert result.method == RewriteMethod.JOINED
        # The topic of the earlier question reaches the retriever.
        assert "عقد العمل" in result.query and result.query.endswith(FOLLOWUP)

    async def test_slow_model_falls_back_to_the_joined_query(self) -> None:
        class Slow(MockLLMProvider):
            async def agenerate(self, messages, parameters=None):
                await asyncio.sleep(1)
                return await super().agenerate(messages, parameters)

        result = await self._rewrite(FOLLOWUP, HISTORY, Slow(), timeout=0.01)
        assert result.method == RewriteMethod.JOINED

    async def test_chained_follow_up_sees_both_earlier_questions(self) -> None:
        history = [
            *HISTORY,
            Turn("user", FOLLOWUP),
            Turn("assistant", "العقد الشفهي يجوز للعامل إثباته بكل طرق الإثبات."),
        ]
        provider = MockLLMProvider(
            response_sequence=["هل يستحق العامل بعقد شفهي تعويضاً عند فصله؟"]
        )
        result = await self._rewrite("وأستحق تعويض؟", history, provider)
        assert result.method == RewriteMethod.MODEL
        prompt = provider.recorded_calls[0][-1].content
        assert EARLIER in prompt and FOLLOWUP in prompt


# --- in the chat ----------------------------------------------------------------


def msg(sender: str, content: str, citations=None) -> Message:
    return Message(sender=sender, content=content, citations=citations)


def answered() -> AssistantReply:
    return AssistantReply(
        kind=ReplyKind.ANSWERED,
        claims=[ReplyClaim(text="نعم.", source_ids=["S1"], supported=True)],
        citations=[],
    )


REWRITE_ON = RagSettings(
    top_k=3, max_distance=None, min_score=0.4, rewrite_followups=True
)


def _db(*latest_first: Message) -> Mock:
    db = Mock(spec=Session)
    db.scalars.return_value = list(latest_first)
    return db


def _earlier_db() -> Mock:
    return _db(msg("assistant", EARLIER_ANSWER, [{"id": "S1"}]), msg("user", EARLIER))


async def _ask(db, provider, rag=REWRITE_ON, question=FOLLOWUP) -> dict:
    seen: dict = {}

    async def fake_answer(q, **kwargs):
        seen["question"] = q
        seen.update(kwargs)
        return Mock()

    existing = Conversation(id=uuid.uuid4(), user_id=uuid.uuid4(), type="qa")
    with (
        patch.object(chat_svc, "answer_question", fake_answer),
        patch.object(chat_svc, "present_outcome", return_value=answered()),
    ):
        await ask(
            db,
            user_id=existing.user_id,
            conversation=existing,
            question=question,
            embedder=Mock(),
            provider=provider,
            rag=rag,
        )
    return seen


def test_history_is_oldest_first_and_skips_notices() -> None:
    db = _db(
        msg("assistant", MESSAGES_AR[ReplyKind.NO_SOURCE], []),
        msg("user", "سؤال بلا مصدر"),
        msg("assistant", EARLIER_ANSWER, [{"id": "S1"}]),
        msg("user", EARLIER),
    )
    history = conversation_history(db, Mock(id=uuid.uuid4()))
    assert history == [
        Turn("user", EARLIER),
        Turn("assistant", EARLIER_ANSWER),
        Turn("user", "سؤال بلا مصدر"),
    ]


@pytest.mark.anyio
class TestChatRewrite:
    async def test_follow_up_is_answered_as_the_standalone_question(self) -> None:
        db = _earlier_db()
        provider = MockLLMProvider(response_sequence=[REWRITE])
        seen = await _ask(db, provider)
        assert seen["question"] == REWRITE
        # A rewrite is not a clarification: the chain may still ask once.
        assert seen["allow_clarification"] is True
        # The client's message is saved in their own words.
        saved = [m.content for m in chat_svc_added(db) if m.sender == "user"]
        assert saved == [FOLLOWUP]

    async def test_model_down_still_searches_with_the_earlier_question(self) -> None:
        seen = await _ask(_earlier_db(), MockLLMProvider(should_fail=True))
        assert seen["question"] == f"{EARLIER} {FOLLOWUP}"

    async def test_turned_off_sends_the_question_as_written(self) -> None:
        provider = MockLLMProvider(response_sequence=[REWRITE])
        rag = RagSettings(top_k=3, max_distance=None, min_score=0.4)
        seen = await _ask(_earlier_db(), provider, rag=rag)
        assert seen["question"] == FOLLOWUP
        assert provider.recorded_calls == []

    async def test_first_question_of_a_chat_is_not_rewritten(self) -> None:
        provider = MockLLMProvider(response_sequence=[REWRITE])
        seen = await _ask(_db(), provider)
        assert seen["question"] == FOLLOWUP
        assert provider.recorded_calls == []

    async def test_reply_to_a_clarification_is_not_rewritten(self) -> None:
        db = _db(msg("assistant", "هل تقصد عقد العمل؟", []), msg("user", "عقدي"))
        provider = MockLLMProvider(response_sequence=[REWRITE])
        seen = await _ask(db, provider, question="أيوه عقد العمل")
        assert seen["question"].startswith("عقدي")
        assert seen["allow_clarification"] is False
        assert provider.recorded_calls == []

    async def test_stream_answers_the_standalone_question(self) -> None:
        seen: dict = {}

        async def fake_answer(q, **kwargs):
            seen["question"] = q
            return Mock()

        existing = Conversation(id=uuid.uuid4(), user_id=uuid.uuid4(), type="qa")
        with (
            patch.object(chat_svc, "answer_question", fake_answer),
            patch.object(chat_svc, "present_outcome", return_value=answered()),
        ):
            events = [
                e
                async for e in ask_stream(
                    _earlier_db(),
                    user_id=existing.user_id,
                    conversation=existing,
                    question=FOLLOWUP,
                    embedder=Mock(),
                    provider=MockLLMProvider(response_sequence=[REWRITE]),
                    rag=REWRITE_ON,
                )
            ]
        assert events[0]["type"] == "started"
        assert seen["question"] == REWRITE


def chat_svc_added(db: Mock) -> list[Message]:
    return [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], Message)]


def test_chat_settings_turn_the_rewrite_on() -> None:
    settings = Mock(
        rag_chat_top_k=3,
        rag_max_distance=None,
        retrieval_min_score=0.4,
        rag_repair_answers=False,
        rag_chat_max_claims=3,
        rag_chat_source_chars=1000,
        rag_followup_rewrite=True,
        rag_followup_timeout_seconds=12.0,
    )
    rag = RagSettings.for_chat(settings)
    assert rag.rewrite_followups is True
    assert rag.followup_timeout_seconds == 12.0


def test_settings_default_to_rewriting() -> None:
    from app.core.config import Settings

    settings = Settings(_env_file=None)
    assert settings.rag_followup_rewrite is True
    assert settings.rag_followup_timeout_seconds == 20.0
