"""Placeholders through the real call path (SCRUM-532/533 with SCRUM-526).

The placeholder filter is registered here only (never at app startup), the
real ``OpenAIProvider`` sends to a fake ``urlopen`` that records every request,
and the legal chat / intake code runs unchanged. Checked: the model never
receives a real value, and what the user gets (and what structured output
parses to) has the exact real values back, including values with quotes,
backslashes and newlines.
"""

import io
import json
import types
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from redaction_fakes import FakeDetector
from services.intake import service as intake_svc
from services.intake.agent import new_intake_state, run_turn
from services.intake.service import take_turn
from services.llm import outbound
from services.llm.models import LLMMessage
from services.llm.providers import local as local_module
from services.llm.providers.openai import OpenAIProvider
from services.llm.redaction import (
    EntityType,
    InMemoryPlaceholderStore,
    RedactionScope,
    build_placeholder_filter,
    redaction_scope,
)
from services.llm.redaction.scope import in_scope
from services.rag import chat as chat_svc
from services.rag.chain import answer_question
from services.rag.chat import RagSettings, ask, ask_stream, reply_text
from sqlalchemy.orm import Session

from app.db.models import Conversation

NAME = "أحمد محمود"
QUOTED = 'أحمد "الصغير" محمود'
BACKSLASH = "شركة النور\\مصر"
MULTILINE = "15 شارع النصر\nالدور الثالث"
PHONE = "01012345678"
VALUES = {
    NAME: EntityType.PERSON,
    QUOTED: EntityType.PERSON,
    BACKSLASH: EntityType.PERSON,
    MULTILINE: EntityType.ADDRESS,
    PHONE: EntityType.PHONE,
}
# Pieces that must never leave, raw or JSON-escaped.
SECRETS = [NAME, "الصغير", "النور", "الدور الثالث", "شارع النصر", PHONE]

RAG = RagSettings(top_k=8, max_distance=None, min_score=0.0)
ART_111 = SimpleNamespace(
    id=uuid.uuid4(),
    source_type="law",
    source_name="Egyptian Labor Law 12-2003",
    article_number="111",
    source_date=None,
    url=None,
    text="يجب أن يتم الإخطار قبل الإنهاء بشهرين.",
)


# --- fakes -------------------------------------------------------------------


class _Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


def completion(content: str) -> bytes:
    return json.dumps(
        {
            "model": "gpt-test",
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    ).encode()


def sse(*deltas: str) -> bytes:
    lines = [
        {"choices": [{"delta": {"content": d}, "finish_reason": None}]} for d in deltas
    ]
    lines.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    out = "".join(f"data: {json.dumps(x, ensure_ascii=False)}\n\n" for x in lines)
    return (out + "data: [DONE]\n\n").encode()


class Net:
    """``urlopen`` answering from a script and keeping every request body."""

    def __init__(self) -> None:
        self.outcomes: list[bytes] = []
        self.bodies: list[str] = []

    def urlopen(self, req, timeout=None):
        self.bodies.append(req.data.decode("utf-8"))
        return _Response(self.outcomes.pop(0))

    def sent_text(self) -> str:
        """Every message content the model received, as decoded text."""
        return "\n".join(
            m["content"] for body in self.bodies for m in json.loads(body)["messages"]
        )


class FakeEmbedder:
    async def embed_query(self, text: str) -> list[float]:
        return [0.01] * 1024


class FakeRetriever:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def retrieve(self, embedding, *, limit: int):
        return [(ART_111, 0.1)]


@pytest.fixture
def net(monkeypatch) -> Net:
    fake = Net()
    monkeypatch.setattr("urllib.request.urlopen", fake.urlopen)
    clock = types.SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda s: None)
    monkeypatch.setattr(local_module, "time", clock)
    return fake


@pytest.fixture
def store(monkeypatch) -> InMemoryPlaceholderStore:
    """The filter, registered for this test only."""
    store = InMemoryPlaceholderStore()
    monkeypatch.setattr(outbound, "_filter", None)
    outbound.register_outbound_filter(
        build_placeholder_filter(FakeDetector(VALUES), store=store)
    )
    return store


@pytest.fixture
def provider(store) -> OpenAIProvider:
    return OpenAIProvider(
        model_name="gpt-test", api_key="sk-test", allow_unredacted=False
    )


def assert_nothing_leaked(net: Net) -> None:
    assert net.bodies, "the model was never called"
    sent = net.sent_text()
    for secret in SECRETS:
        assert secret not in sent
    for body in net.bodies:  # nor in the raw request (escaped forms)
        for secret in SECRETS:
            assert secret not in body
            assert json.dumps(secret, ensure_ascii=False)[1:-1] not in body


def legal_answer(*claims: str) -> str:
    return json.dumps(
        {
            "status": "answered",
            "claims": [{"text": c, "source_ids": ["S1"]} for c in claims],
        },
        ensure_ascii=False,
    )


def seed(store, scope: RedactionScope) -> None:
    """A previous turn mapped every value: [شخص_1] NAME, [شخص_2] QUOTED,
    [شخص_3] BACKSLASH, [عنوان_1] MULTILINE, [هاتف_1] PHONE."""
    f = build_placeholder_filter(FakeDetector(VALUES), store=store)
    with redaction_scope(scope.scope_type, scope.scope_id):
        f.prepare([LLMMessage.user(f"{NAME} {QUOTED} {BACKSLASH} {MULTILINE} {PHONE}")])


# --- the legal chat ----------------------------------------------------------


@pytest.mark.anyio
async def test_answer_question_structured_output_gets_exact_values(
    net, store, provider
) -> None:
    scope = RedactionScope("conversation", uuid.uuid4())
    seed(store, scope)
    net.outcomes = [
        completion(
            legal_answer(
                "يحق لـ [شخص_2] الإخطار قبل الإنهاء بشهرين.",
                "[شخص_3] ملزمة بالإخطار قبل الإنهاء بشهرين.",
                "يُرسل الإخطار إلى [عنوان_1] قبل الإنهاء بشهرين.",
            )
        )
    ]
    outcome = await in_scope(
        scope,
        answer_question(
            f"أنا {QUOTED} وأعمل في {BACKSLASH}، عنواني {MULTILINE}. ما مهلة الإخطار؟",
            embedder=FakeEmbedder(),
            retriever=FakeRetriever(),
            provider=provider,
            min_score=0.0,
        ),
    )
    assert outcome.ok, outcome.failure
    texts = [c.text for c in outcome.answer.claims]
    assert texts[0] == f"يحق لـ {QUOTED} الإخطار قبل الإنهاء بشهرين."
    assert texts[1] == f"{BACKSLASH} ملزمة بالإخطار قبل الإنهاء بشهرين."
    assert texts[2] == f"يُرسل الإخطار إلى {MULTILINE} قبل الإنهاء بشهرين."
    assert_nothing_leaked(net)
    assert "[شخص_2]" in net.sent_text()


@pytest.mark.anyio
async def test_repair_prompt_quoting_the_reply_does_not_leak(
    net, store, provider
) -> None:
    """An invalid first reply is quoted back (restored) in the repair prompt."""
    scope = RedactionScope("conversation", uuid.uuid4())
    seed(store, scope)
    invalid = (
        '{"status": "answered", "claims": [{"text": "[شخص_2] و[عنوان_1]"}], "x": 1}'
    )
    net.outcomes = [
        completion(invalid),
        completion(legal_answer("يحق لـ [شخص_2] الإخطار قبل الإنهاء بشهرين.")),
    ]
    outcome = await in_scope(
        scope,
        answer_question(
            f"أنا {QUOTED}، ما مهلة الإخطار؟",
            embedder=FakeEmbedder(),
            retriever=FakeRetriever(),
            provider=provider,
            min_score=0.0,
        ),
    )
    assert outcome.ok and len(net.bodies) == 2
    assert (
        outcome.answer.claims[0].text == f"يحق لـ {QUOTED} الإخطار قبل الإنهاء بشهرين."
    )
    assert_nothing_leaked(net)


async def _two_chat_turns(net, provider) -> tuple[uuid.UUID, str, str]:
    """Two ``chat.ask`` turns in one conversation (the chat streams the model
    call even here: services.rag.fast)."""
    db = Mock(spec=Session)
    db.scalars.return_value = []
    net.outcomes = [
        sse(legal_answer("يحق لـ [شخص_1] الإخطار قبل الإنهاء بشهرين.")),
        sse(legal_answer("وهاتف [شخص_1] هو [هاتف_1] للإخطار قبل الإنهاء بشهرين.")),
    ]
    with patch.object(chat_svc, "PgVectorRetriever", FakeRetriever):
        conversation_id, first = await ask(
            db,
            user_id=uuid.uuid4(),
            conversation=None,
            question=f"اسمي {NAME}، ما مهلة الإخطار؟",
            embedder=FakeEmbedder(),
            provider=provider,
            rag=RAG,
        )
        conversation = Conversation(id=conversation_id, user_id=uuid.uuid4(), type="qa")
        _, second = await ask(
            db,
            user_id=conversation.user_id,
            conversation=conversation,
            question=f"ورقمي {PHONE}، و{NAME} يسأل مرة أخرى",
            embedder=FakeEmbedder(),
            provider=provider,
            rag=RAG,
        )
    return conversation_id, reply_text(first), reply_text(second)


@pytest.mark.anyio
async def test_chat_ask_never_sends_values_and_restores_them(
    net, store, provider
) -> None:
    _, first, second = await _two_chat_turns(net, provider)
    assert first == f"يحق لـ {NAME} الإخطار قبل الإنهاء بشهرين."
    assert second == f"وهاتف {NAME} هو {PHONE} للإخطار قبل الإنهاء بشهرين."
    assert_nothing_leaked(net)
    first_q, second_q = (json.loads(b)["messages"][-1]["content"] for b in net.bodies)
    assert "[شخص_1]" in first_q and "[شخص_1]" in second_q and "[هاتف_1]" in second_q


@pytest.mark.anyio
async def test_chat_ask_keeps_one_mapping_per_conversation(
    net, store, provider
) -> None:
    conversation_id, _, _ = await _two_chat_turns(net, provider)
    mapping = store.load(RedactionScope("conversation", conversation_id))
    assert {r.placeholder: r.value for r in mapping} == {
        "[شخص_1]": NAME,
        "[هاتف_1]": PHONE,
    }


@pytest.mark.anyio
async def test_chat_stream_never_sends_or_shows_placeholders(
    net, store, provider
) -> None:
    answer = legal_answer(
        "يحق لـ [شخص_1] الإخطار قبل الإنهاء بشهرين.",
        "على [شخص_1] انتظار مهلة الإخطار قبل الإنهاء بشهرين.",
    )
    # Cut so that placeholders are split across pieces.
    net.outcomes = [sse(*[answer[i : i + 7] for i in range(0, len(answer), 7)])]
    db = Mock(spec=Session)
    with patch.object(chat_svc, "PgVectorRetriever", FakeRetriever):
        events = [
            e
            async for e in ask_stream(
                db,
                user_id=uuid.uuid4(),
                conversation=None,
                question=f"اسمي {NAME}، ما مهلة الإخطار؟",
                embedder=FakeEmbedder(),
                provider=provider,
                rag=RagSettings(
                    top_k=8, max_distance=None, min_score=0.0, max_claims=3
                ),
            )
        ]
    shown = json.dumps(events, ensure_ascii=False)
    assert "شخص_" not in shown and "[شخص" not in shown
    claims = [e["claim"]["text"] for e in events if e["type"] == "claim"]
    assert claims and all(NAME in c for c in claims)
    assert events[-1]["type"] == "reply"
    assert_nothing_leaked(net)


@pytest.mark.anyio
async def test_chat_stream_uses_the_conversation_mapping(net, store, provider) -> None:
    answer = legal_answer("يحق لـ [شخص_1] الإخطار قبل الإنهاء بشهرين.")
    net.outcomes = [sse(answer)]
    with patch.object(chat_svc, "PgVectorRetriever", FakeRetriever):
        events = [
            e
            async for e in ask_stream(
                Mock(spec=Session),
                user_id=uuid.uuid4(),
                conversation=None,
                question=f"اسمي {NAME}، ما مهلة الإخطار؟",
                embedder=FakeEmbedder(),
                provider=provider,
                rag=RagSettings(
                    top_k=8, max_distance=None, min_score=0.0, max_claims=3
                ),
            )
        ]
    conversation_id = uuid.UUID(events[0]["conversation_id"])
    assert store.load(RedactionScope("conversation", conversation_id))


# --- the intake --------------------------------------------------------------


def intake_run(**overrides):
    intake = new_intake_state()
    intake["turns"] = [
        {"role": "agent", "content": "من هم أطراف النزاع؟", "field": "parties"}
    ]
    intake["asked"] = {"parties": 1}
    intake["agent_questions"] = 1
    base = dict(
        id=uuid.uuid4(),
        kind="intake",
        status="running",
        conversation_id=uuid.uuid4(),
        case_id=None,
        state={"phase": "INTAKE", "context": {"messages": []}, "intake": intake},
    )
    return SimpleNamespace(**(base | overrides))


@pytest.mark.anyio
async def test_take_turn_restores_exact_values_into_the_intake(
    net, store, provider
) -> None:
    r = intake_run()
    message = f"أنا {QUOTED} والطرف الآخر {BACKSLASH}"
    net.outcomes = [
        completion(
            json.dumps(
                {"fields": {"parties": "[شخص_1] ضد [شخص_2]"}}, ensure_ascii=False
            )
        )
    ]
    with (
        patch.object(intake_svc, "get_run", side_effect=[r, r]),
        patch.object(intake_svc, "log_event"),
    ):
        saved, outcome = await take_turn(
            Mock(spec=Session),
            provider,
            r.id,
            actor_id=uuid.uuid4(),
            client_message=message,
        )
    fields = saved.state["intake"]["fields"]
    assert fields["parties"]["value"] == f"{QUOTED} ضد {BACKSLASH}"
    assert_nothing_leaked(net)
    # The intake uses the chat conversation's mapping.
    mapping = store.load(RedactionScope("conversation", r.conversation_id))
    assert {m.placeholder: m.value for m in mapping} == {
        "[شخص_1]": QUOTED,
        "[شخص_2]": BACKSLASH,
    }


@pytest.mark.anyio
async def test_take_turn_uses_the_case_scope_once_there_is_a_case(
    net, store, provider
) -> None:
    case_id = uuid.uuid4()
    r = intake_run(case_id=case_id)
    net.outcomes = [completion('{"fields": {"parties": "[شخص_1]"}}')]
    with (
        patch.object(intake_svc, "get_run", side_effect=[r, r]),
        patch.object(intake_svc, "log_event"),
    ):
        await take_turn(
            Mock(spec=Session),
            provider,
            r.id,
            actor_id=uuid.uuid4(),
            client_message=f"أنا {NAME}",
        )
    assert store.load(RedactionScope("case", case_id))
    assert not store.load(RedactionScope("conversation", r.conversation_id))


@pytest.mark.anyio
async def test_run_turn_multiline_value_parses_exactly(net, store, provider) -> None:
    scope = RedactionScope("conversation", uuid.uuid4())
    state = intake_run().state["intake"]
    message = f"الطرف الآخر {QUOTED} وعنوانه {MULTILINE}"
    net.outcomes = [
        completion(
            json.dumps(
                {"fields": {"parties": "[شخص_1]، [عنوان_1]"}}, ensure_ascii=False
            )
        )
    ]
    outcome = await in_scope(scope, run_turn(provider, state, message))
    value = outcome.state["fields"]["parties"]["value"]
    assert value is not None and QUOTED in value
    assert_nothing_leaked(net)
    raw = json.loads(net.bodies[0])
    assert any("[عنوان_1]" in m["content"] for m in raw["messages"])
