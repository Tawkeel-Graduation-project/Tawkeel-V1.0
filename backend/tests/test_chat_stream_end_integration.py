"""A chat answer whose model stream breaks, through the client and guest chat
against PostgreSQL (SCRUM-487, SCRUM-542; #557 review): what the client sees,
what is saved, and the credit. The providers are the real ones, on a loopback
model server."""

import asyncio
import json
import os
import time
import uuid
from unittest.mock import Mock, patch

import pytest
from services.llm import outbound
from services.llm.fallback import CLOSED, OPEN, CircuitBreaker
from services.llm.usage import Meter, configure_meter
from services.rag import chat as chat_svc
from services.rag.answer_cache import SUGGESTED_QUESTIONS, AnswerCache
from services.rag.chat import RagSettings, ask_stream
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.client.router import get_answer_cache, get_chat_embedder, get_chat_provider
from app.db.models import Message
from app.main import app

if not os.environ.get("TEST_DATABASE_URL"):
    if os.environ.get("CI"):
        pytest.fail(
            "TEST_DATABASE_URL is required in CI but was not set.", pytrace=False
        )
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )

from model_server import (  # noqa: E402
    CUT,
    DONE,
    ERROR,
    FINISH,
    delta,
    event,
    model_server,
    with_fallback,
)
from test_credits_integration import (  # noqa: E402, F401
    _client,
    _rows,
    api,
    db,
    test_engine,
)
from test_guest_sessions_integration import _accept, _auth, _start  # noqa: E402
from test_llm_usage import NOW, PRICE  # noqa: E402
from test_rag_fast import Embedder, Retriever, answer_json  # noqa: E402
from usage_fakes import InMemoryLedger  # noqa: E402

FIRST, SECOND = "مهلة الإخطار شهران.", "الإجازة السنوية 21 يوما."
ONLINE = answer_json((FIRST, ["S1"]), (SECOND, ["S2"]))
LOCAL = "إجابة النموذج المحلي."
ONE_SENTENCE = ONLINE[: ONLINE.index(SECOND)]  # the first sentence is finished
NO_SENTENCE = ONLINE[: ONLINE.index(FIRST) + 5]

BEFORE_TEXT = {
    "html_page": ["<html><body>502 Bad Gateway</body></html>\n"],
    "empty_choices": [event({"choices": []}), DONE],
    "stream_error": [ERROR, DONE],
    "closed_before_text": [delta("")],
    "cut_before_text": [delta(""), CUT],
}
AFTER_TEXT = {
    "closed": [],
    "cut": [CUT],
    "error": [ERROR, DONE],
}


@pytest.fixture
def chat(api, db, monkeypatch):  # noqa: F811
    client, act_as = api
    monkeypatch.setattr(outbound, "_filter", None)
    configure_meter(  # startup installed its own
        Meter(InMemoryLedger(), prices={"gpt-x": PRICE}, clock=lambda: NOW)
    )
    with (
        model_server() as server,
        patch.object(chat_svc, "PgVectorRetriever", lambda db: Retriever()),
    ):
        server.client, server.act_as, server.db = client, act_as, db
        server.local = [delta(answer_json((LOCAL, ["S1"]))), FINISH, DONE]
        server.breaker = CircuitBreaker(threshold=1)
        server.cache = AnswerCache()
        app.dependency_overrides |= {
            get_chat_provider: lambda: with_fallback(server, server.breaker),
            get_chat_embedder: Embedder,
            get_answer_cache: lambda: server.cache,
        }
        yield server
    configure_meter(None)


class Asked:
    """One question on one of the four chat routes, and what came of it."""

    def __init__(self, chat, who: str, how: str) -> None:
        path, headers, user = f"/{who}/chat", {}, None
        if who == "client":
            user = _client(chat.db)
            chat.act_as(user)
        else:
            token = _start(chat.client)
            _accept(chat.client, token)
            headers = _auth(token)
        if how == "stream":
            path += "/stream"
        # A starter question: the only kind the answer cache may keep.
        resp = chat.client.post(
            path, json={"question": SUGGESTED_QUESTIONS[0]}, headers=headers
        )
        assert resp.status_code == 200, resp.text
        lines = [json.loads(line) for line in resp.text.strip().splitlines()]
        self.events = [line.get("type", "reply") for line in lines]
        self.last = lines[-1]
        self.reply = self.last["reply"]
        conversation_id = uuid.UUID(lines[0]["conversation_id"])
        chat.db.expire_all()
        self.saved = list(
            chat.db.scalars(
                select(Message)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.created_at)
            )
        )
        self.credits = [r.reason for r in _rows(chat.db, user)] if user else None


routes = pytest.mark.parametrize("who", ["client", "guest"])
hows = pytest.mark.parametrize("how", ["chat", "stream"])


@routes
@hows
@pytest.mark.parametrize("case", BEFORE_TEXT)
def test_the_local_model_answers_when_openai_sent_nothing(chat, who, how, case) -> None:
    chat.openai = BEFORE_TEXT[case]
    asked = Asked(chat, who, how)
    assert asked.reply["kind"] == "answered" and asked.last["degraded"]
    assert [c["text"] for c in asked.reply["claims"]] == [LOCAL]
    assert [m.content for m in asked.saved[1:]] == [LOCAL]
    assert chat.breaker.state == OPEN
    assert chat.asked == ["openai", "local"]
    if who == "client":  # a real answer: charged like any other
        assert asked.credits == ["monthly_grant", "question"]


@routes
@hows
@pytest.mark.parametrize("case", AFTER_TEXT)
@pytest.mark.parametrize("sentences", [0, 1])
def test_half_an_answer_fails_and_is_given_back(
    chat, who, how, case, sentences
) -> None:
    text = ONE_SENTENCE if sentences else NO_SENTENCE
    chat.openai = [delta(text), *AFTER_TEXT[case]]
    asked = Asked(chat, who, how)
    if how == "stream":  # the reply replaces the sentence shown so far
        assert asked.events == ["started", *["claim"] * sentences, "reply"]
    assert asked.reply["kind"] == "temporarily_unavailable"
    assert asked.reply["claims"] == [] and asked.reply["citations"] == []
    assert asked.reply["notice"]["retryable"] and not asked.last["degraded"]
    # Saved like every other failure: the question and the notice.
    assert [m.sender for m in asked.saved] == ["user", "assistant"]
    assert asked.saved[1].content == asked.reply["notice"]["message_ar"]
    assert chat.asked == ["openai"]  # never restarted on the local model
    assert chat.breaker.state == OPEN and len(chat.cache) == 0
    if who == "client":
        assert asked.credits == ["monthly_grant", "question", "refund"]
        assert asked.last["credits_remaining"] == 30


@routes
@hows
def test_a_whole_answer_is_kept_and_charged(chat, who, how) -> None:
    chat.openai = [delta(ONE_SENTENCE), delta(ONLINE[len(ONE_SENTENCE) :]), FINISH]
    asked = Asked(chat, who, how)
    assert [c["text"] for c in asked.reply["claims"]] == [FIRST, SECOND]
    assert asked.saved[1].content == f"{FIRST}\n{SECOND}"
    assert chat.breaker.state == CLOSED and len(chat.cache) == 1
    if who == "client":
        assert asked.credits == ["monthly_grant", "question"]


@pytest.mark.anyio
@pytest.mark.parametrize("shown", [0, 1])
async def test_a_client_who_stops_is_not_an_openai_failure(chat, shown) -> None:
    def slowly() -> str:
        time.sleep(0.02)
        return delta(" ")

    # After a sentence the answer is finished without the client (SCRUM-542).
    chat.openai = [delta(ONE_SENTENCE if shown else NO_SENTENCE)] + [slowly] * 10
    chat.openai += [delta(ONLINE[len(ONE_SENTENCE) :]), FINISH] if shown else []
    on_left = Mock()
    events = ask_stream(
        Mock(spec=Session),
        user_id=uuid.uuid4(),
        conversation=None,
        question="ما مهلة الإخطار؟",
        embedder=Embedder(),
        provider=with_fallback(chat, chat.breaker),
        rag=RagSettings(top_k=2, max_distance=None, min_score=0.0),
        on_left=on_left,
    )
    for _ in range(1 + shown):
        await anext(events)
    pending = asyncio.ensure_future(anext(events))
    await asyncio.sleep(0.1)
    pending.cancel()  # the client pressed stop
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert (chat.breaker.state, chat.breaker._failures) == (CLOSED, [])
    assert chat.asked == ["openai"]
    assert on_left.call_args.args[0] == ("answered" if shown else None)
