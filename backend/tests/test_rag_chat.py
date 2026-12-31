"""Legal assistant chat endpoint and service (SCRUM-461)."""

import uuid
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from services.rag import chat as chat_svc
from services.rag.chat import (
    RagSettings,
    ask,
    ask_stream,
    reply_text,
    stored_citations,
)
from services.rag.presenter import AssistantReply, ReplyClaim, ReplyKind
from services.rag.schemas import Citation
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.client.router import get_answer_cache, get_chat_embedder, get_chat_provider
from app.client.schemas import IntakeCitation
from app.credits.charging import QuestionCharge, get_question_charge
from app.db.models import Conversation, Message, User
from app.db.session import get_db
from app.main import app

RAG = RagSettings(top_k=8, max_distance=None, min_score=0.5)


def answered() -> AssistantReply:
    return AssistantReply(
        kind=ReplyKind.ANSWERED,
        claims=[
            ReplyClaim(text="مهلة الإخطار شهران.", source_ids=["S1"], supported=True)
        ],
        citations=[
            Citation(
                label="S1",
                chunk_id=uuid.uuid4(),
                source_type="law",
                source_name="قانون العمل رقم 12 لسنة 2003",
                article_number="111",
                excerpt="يجب أن يتم الإخطار قبل الإنهاء بشهرين",
            )
        ],
    )


def added(db: Mock, kind: type) -> list:
    return [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], kind)]


class FailingEmbedder:
    async def embed_query(self, text: str) -> list[float]:
        raise RuntimeError("ollama down")


# --- service -----------------------------------------------------------------


@pytest.mark.anyio
class TestAsk:
    async def test_new_conversation_saves_question_and_reply(self) -> None:
        db = Mock(spec=Session)
        user_id = uuid.uuid4()
        with (
            patch.object(chat_svc, "answer_question", AsyncMock()),
            patch.object(chat_svc, "present_outcome", return_value=answered()),
        ):
            conversation_id, reply = await ask(
                db,
                user_id=user_id,
                conversation=None,
                question="ما مهلة الإخطار؟",
                embedder=Mock(),
                provider=Mock(),
                rag=RAG,
            )
        (conversation,) = added(db, Conversation)
        assert conversation.id == conversation_id
        assert conversation.user_id == user_id and conversation.type == "qa"
        question, answer = added(db, Message)
        assert (question.sender, question.content) == ("user", "ما مهلة الإخطار؟")
        assert (answer.sender, answer.content) == ("assistant", "مهلة الإخطار شهران.")
        assert answer.citations[0]["sourceName"] == "قانون العمل رقم 12 لسنة 2003"
        # The question is committed before the model call, the reply after.
        assert db.commit.call_count == 2
        assert reply.kind == ReplyKind.ANSWERED

    async def test_existing_conversation_is_continued(self) -> None:
        db = Mock(spec=Session)
        db.scalars.return_value = []
        existing = Conversation(id=uuid.uuid4(), user_id=uuid.uuid4(), type="qa")
        with (
            patch.object(chat_svc, "answer_question", AsyncMock()),
            patch.object(chat_svc, "present_outcome", return_value=answered()),
        ):
            conversation_id, _ = await ask(
                db,
                user_id=existing.user_id,
                conversation=existing,
                question="وماذا لو؟",
                embedder=Mock(),
                provider=Mock(),
                rag=RAG,
            )
        assert conversation_id == existing.id
        assert added(db, Conversation) == []
        assert {m.conversation_id for m in added(db, Message)} == {existing.id}

    async def test_embedding_down_becomes_a_readable_reply(self) -> None:
        db = Mock(spec=Session)
        _, reply = await ask(
            db,
            user_id=uuid.uuid4(),
            conversation=None,
            question="ما مهلة الإخطار؟",
            embedder=FailingEmbedder(),
            provider=Mock(),
            rag=RAG,
        )
        assert reply.kind == ReplyKind.TEMPORARILY_UNAVAILABLE
        assistant = added(db, Message)[-1]
        assert assistant.content == reply.notice.message_ar
        assert assistant.citations == []


def test_reply_text_for_each_kind() -> None:
    assert reply_text(answered()) == "مهلة الإخطار شهران."
    clarify = AssistantReply(
        kind=ReplyKind.CLARIFICATION, clarification_question="هل العقد محدد المدة؟"
    )
    assert reply_text(clarify) == "هل العقد محدد المدة؟"


def test_citations_use_the_chat_ui_shape() -> None:
    (citation,) = stored_citations(answered())
    assert citation == {
        "id": "S1",
        "sourceType": "تشريع مصري",
        "sourceName": "قانون العمل رقم 12 لسنة 2003",
        "articleNumber": "المادة 111",
        "text": "يجب أن يتم الإخطار قبل الإنهاء بشهرين",
    }


def test_saved_citations_keep_the_editors_notes() -> None:
    reply = answered()
    notes = ["قضت المحكمة الدستورية العليا بعدم دستورية هذه المادة"]
    noted = reply.citations[0].model_copy(update={"notes": notes})
    (saved,) = stored_citations(reply.model_copy(update={"citations": [noted]}))

    assert saved["notes"] == notes
    assert "ملاحظة" not in saved["text"]
    # The intake reads the saved shape back.
    assert IntakeCitation.model_validate(saved).notes == notes


# --- endpoint ----------------------------------------------------------------


@pytest.fixture
def api():
    db = Mock(spec=Session)
    user = User(
        id=uuid.uuid4(), email="c@example.com", role="client", password_hash="h"
    )
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_chat_provider] = lambda: Mock()
    app.dependency_overrides[get_chat_embedder] = lambda: Mock()
    app.dependency_overrides[get_answer_cache] = lambda: None
    # Unlimited: these tests use a mock database (credits: SCRUM-542 tests).
    app.dependency_overrides[get_question_charge] = lambda: QuestionCharge(
        None, None, "k"
    )
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, user, db
    finally:
        app.dependency_overrides.clear()


class TestChatEndpoint:
    def test_answers_and_returns_the_conversation(self, api) -> None:
        client, _, _ = api
        with (
            patch.object(chat_svc, "answer_question", AsyncMock()),
            patch.object(chat_svc, "present_outcome", return_value=answered()),
        ):
            resp = client.post("/client/chat", json={"question": "ما مهلة الإخطار؟"})
        assert resp.status_code == 200
        data = resp.json()
        uuid.UUID(data["conversation_id"])
        assert data["reply"]["kind"] == "answered"
        assert data["reply"]["claims"][0]["source_ids"] == ["S1"]
        assert data["reply"]["citations"][0]["article_number"] == "111"

    @pytest.mark.parametrize("body", [{}, {"question": ""}, {"question": "x" * 2001}])
    def test_invalid_question_is_422(self, api, body) -> None:
        client, _, _ = api
        assert client.post("/client/chat", json=body).status_code == 422

    def test_other_clients_conversation_is_forbidden(self, api) -> None:
        client, _, db = api
        db.scalar.return_value = Conversation(
            id=uuid.uuid4(), user_id=uuid.uuid4(), type="qa"
        )
        with patch.object(chat_svc, "answer_question", AsyncMock()) as answer:
            resp = client.post(
                "/client/chat",
                json={"question": "س", "conversation_id": str(uuid.uuid4())},
            )
        assert resp.status_code == 403
        answer.assert_not_called()

    def test_non_qa_conversation_is_422(self, api) -> None:
        client, user, db = api
        db.scalar.return_value = Conversation(
            id=uuid.uuid4(), user_id=user.id, type="intake"
        )
        resp = client.post(
            "/client/chat", json={"question": "س", "conversation_id": str(uuid.uuid4())}
        )
        assert resp.status_code == 422


# --- streaming with progress (SCRUM-462) -------------------------------------


def grounded(text: str, supported: bool = True):
    from services.rag.schemas import GroundedClaim, UnsupportedReason

    return GroundedClaim(
        text=text,
        source_ids=["S1"] if supported else [],
        supported=supported,
        unsupported_reason=None if supported else UnsupportedReason.NO_SOURCE_CITED,
    )


def test_chat_settings_come_from_the_chat_fields() -> None:
    settings = Mock(
        rag_chat_top_k=3,
        rag_max_distance=None,
        retrieval_min_score=0.5,
        rag_repair_answers=False,
        rag_chat_max_claims=4,
        rag_chat_source_chars=1000,
    )
    rag = RagSettings.for_chat(settings)
    assert (rag.top_k, rag.max_claims, rag.source_chars, rag.repair) == (
        3,
        4,
        1000,
        False,
    )


@pytest.mark.anyio
async def test_a_disconnect_at_send_stops_the_answer_before_settling() -> None:
    """SCRUM-542 review: a client gone while a line is being sent leaves the
    body suspended, its answer still using the session; it is stopped before
    the credit is settled on that session."""
    from app.client.router import chat_stream_response

    order: list[str] = []

    async def events():
        try:
            yield {"type": "started", "conversation_id": str(uuid.uuid4())}
            yield {"type": "reply", "reply": {"kind": "answered"}}
        finally:
            order.append("answer stopped")

    credit = Mock()
    credit.settle.side_effect = lambda *_: order.append("settled")
    resp = chat_stream_response(events(), Mock(), credit, 1)

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("client gone")

    with pytest.raises(Exception):  # noqa: B017 - ClientDisconnect
        await resp({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert order[:2] == ["answer stopped", "settled"]


@pytest.mark.anyio
class TestAskStream:
    async def _events(self, fake_answer) -> tuple[list[dict], Mock]:
        db = Mock(spec=Session)
        with (
            patch.object(chat_svc, "answer_question", fake_answer),
            patch.object(chat_svc, "present_outcome", return_value=answered()),
        ):
            events = [
                e
                async for e in ask_stream(
                    db,
                    user_id=uuid.uuid4(),
                    conversation=None,
                    question="ما مهلة الإخطار؟",
                    embedder=Mock(),
                    provider=Mock(),
                    rag=RAG,
                )
            ]
        return events, db

    async def test_a_client_gone_waits_for_the_answer_to_stop(self) -> None:
        """SCRUM-542 review: the answer may still hold the session in a
        retrieval thread; a cancelled stream waits for it to stop, so the
        caller can settle the credit on that session."""
        import asyncio

        stopped = asyncio.Event()

        async def fake_answer(question, **kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)  # the retrieval thread finishing
                stopped.set()
                raise

        with patch.object(chat_svc, "answer_question", fake_answer):
            events = ask_stream(
                Mock(spec=Session),
                user_id=uuid.uuid4(),
                conversation=None,
                question="ما مهلة الإخطار؟",
                embedder=Mock(),
                provider=Mock(),
                rag=RAG,
            )
            assert (await events.__anext__())["type"] == "started"
            pending = asyncio.ensure_future(events.__anext__())
            await asyncio.sleep(0.01)
            pending.cancel()  # the client went away
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert stopped.is_set()

    @pytest.mark.parametrize("gone", ["at_send", "while_waiting"])
    @pytest.mark.parametrize("ends_in", ["answer", "failure_notice", "exception"])
    async def test_a_client_gone_after_a_claim_still_gets_the_answer_saved(
        self, gone, ends_in
    ) -> None:
        """#557 review: the question stays charged after a claim, so its answer
        is finished and saved; if it fails, the credit can be given back."""
        import asyncio

        async def fake_answer(question, *, on_claim, **kwargs):
            on_claim(grounded("مهلة الإخطار شهران."))
            await asyncio.sleep(0.05)  # the model is still writing
            if ends_in == "exception":
                raise RuntimeError("boom")
            return Mock()

        reply = (
            answered()
            if ends_in == "answer"
            else AssistantReply(kind=ReplyKind.ANSWER_FAILED)
        )
        db, on_left = Mock(spec=Session), Mock()
        with (
            patch.object(chat_svc, "answer_question", fake_answer),
            patch.object(chat_svc, "present_outcome", return_value=reply),
        ):
            events = ask_stream(
                db,
                user_id=uuid.uuid4(),
                conversation=None,
                question="ما مهلة الإخطار؟",
                embedder=Mock(),
                provider=Mock(),
                rag=RAG,
                on_left=on_left,
            )
            started = await events.__anext__()
            assert (await events.__anext__())["type"] == "claim"
            if gone == "at_send":
                await events.aclose()
            else:
                pending = asyncio.ensure_future(events.__anext__())
                await asyncio.sleep(0.01)
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
        saved = [] if ends_in == "exception" else ["assistant"]
        assert [m.sender for m in added(db, Message)] == ["user", *saved]
        kind = None if ends_in == "exception" else reply.kind
        on_left.assert_called_once_with(kind, uuid.UUID(started["conversation_id"]))

    async def test_a_client_gone_before_a_claim_saves_nothing(self) -> None:
        import asyncio

        async def fake_answer(question, **kwargs):
            await asyncio.sleep(10)

        db, on_left = Mock(spec=Session), Mock()
        with patch.object(chat_svc, "answer_question", fake_answer):
            events = ask_stream(
                db,
                user_id=uuid.uuid4(),
                conversation=None,
                question="ما مهلة الإخطار؟",
                embedder=Mock(),
                provider=Mock(),
                rag=RAG,
                on_left=on_left,
            )
            await events.__anext__()
            pending = asyncio.ensure_future(events.__anext__())
            await asyncio.sleep(0.01)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert [m.sender for m in added(db, Message)] == ["user"]
        assert on_left.call_args.args[0] is None

    async def test_a_cancelled_stream_waits_without_spinning(self) -> None:
        """SCRUM-542 review: under Starlette's task group anyio cancels the
        waiting task again on every tick; the wait for the answer must not
        turn that into a busy loop."""
        import asyncio

        import anyio

        stopped = asyncio.Event()

        async def fake_answer(question, **kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(0.1)  # the retrieval thread finishing
                stopped.set()
                raise

        real_wait, waits = asyncio.wait, 0

        async def counting_wait(*args, **kwargs):
            nonlocal waits
            waits += 1
            return await real_wait(*args, **kwargs)

        with (
            patch.object(chat_svc, "answer_question", fake_answer),
            patch.object(chat_svc.asyncio, "wait", counting_wait),
        ):
            events = ask_stream(
                Mock(spec=Session),
                user_id=uuid.uuid4(),
                conversation=None,
                question="ما مهلة الإخطار؟",
                embedder=Mock(),
                provider=Mock(),
                rag=RAG,
            )

            async def consume():
                async for _ in events:
                    pass

            async with anyio.create_task_group() as group:
                group.start_soon(consume)
                await anyio.sleep(0.01)
                group.cancel_scope.cancel()  # the client went away
        assert stopped.is_set()
        assert waits < 10

    async def test_sentences_arrive_before_the_reply(self) -> None:
        import asyncio

        async def fake_answer(question, *, on_claim, **kwargs):
            on_claim(grounded("مهلة الإخطار شهران."))
            await asyncio.sleep(0.05)  # the model is still writing
            on_claim(grounded("كلام بدون سند.", supported=False))
            return Mock()

        events, db = await self._events(fake_answer)
        assert [e["type"] for e in events] == ["started", "claim", "claim", "reply"]
        assert events[1]["claim"] == {
            "text": "مهلة الإخطار شهران.",
            "source_ids": ["S1"],
            "supported": True,
        }
        assert events[2]["claim"]["supported"] is False
        assert events[3]["reply"]["kind"] == "answered"
        assert events[0]["conversation_id"] == str(added(db, Conversation)[0].id)
        assert [m.sender for m in added(db, Message)] == ["user", "assistant"]

    async def test_no_sources_are_sent_before_the_answer(self) -> None:
        async def fake_answer(question, *, on_claim, **kwargs):
            assert "on_sources" not in kwargs
            return Mock()  # e.g. a refusal: no sentences

        events, _ = await self._events(fake_answer)
        assert [e["type"] for e in events] == ["started", "reply"]

    async def test_chat_speed_settings_and_cache_are_passed(self) -> None:
        seen = {}

        async def fake_answer(question, **kwargs):
            seen.update(kwargs)
            return Mock()

        db = Mock(spec=Session)
        cache = Mock()
        rag = RagSettings(
            top_k=3, max_distance=None, min_score=0.5, max_claims=4, source_chars=900
        )
        with (
            patch.object(chat_svc, "answer_question", fake_answer),
            patch.object(chat_svc, "present_outcome", return_value=answered()),
        ):
            _ = [
                e
                async for e in ask_stream(
                    db,
                    user_id=uuid.uuid4(),
                    conversation=None,
                    question="س",
                    embedder=Mock(),
                    provider=Mock(),
                    rag=rag,
                    cache=cache,
                )
            ]
        assert (seen["top_k"], seen["max_claims"], seen["source_chars"]) == (3, 4, 900)
        assert seen["cache"] is cache


class TestChatStreamEndpoint:
    def test_streams_ndjson_events(self, api) -> None:
        client, _, _ = api

        async def fake_answer(question, *, on_claim, **kwargs):
            on_claim(grounded("مهلة الإخطار شهران."))
            return Mock()

        with (
            patch.object(chat_svc, "answer_question", fake_answer),
            patch.object(chat_svc, "present_outcome", return_value=answered()),
        ):
            resp = client.post("/client/chat/stream", json={"question": "س"})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/x-ndjson")
        import json as _json

        kinds = [_json.loads(line)["type"] for line in resp.text.splitlines()]
        assert kinds == ["started", "claim", "reply"]

    def test_checks_happen_before_streaming(self, api) -> None:
        client, _, db = api
        db.scalar.return_value = Conversation(
            id=uuid.uuid4(), user_id=uuid.uuid4(), type="qa"
        )
        resp = client.post(
            "/client/chat/stream",
            json={"question": "س", "conversation_id": str(uuid.uuid4())},
        )
        assert resp.status_code == 403


# --- one clarification at most (SCRUM-462) ----------------------------------


def msg(sender: str, content: str, citations=None) -> Message:
    return Message(sender=sender, content=content, citations=citations)


CLARIFY = "هل تقصد تأخير المرتب الشهري؟"


class TestClarifiedQuestion:
    def _db(self, *latest_first: Message) -> Mock:
        db = Mock(spec=Session)
        db.scalars.return_value = list(latest_first)
        return db

    def test_reply_to_a_clarification_is_sent_with_the_question(self) -> None:
        db = self._db(msg("assistant", CLARIFY, []), msg("user", "مرتبي اتأخر"))
        combined = chat_svc.clarified_question(db, Mock(id=uuid.uuid4()), "أيوه الشهري")
        assert combined.startswith("مرتبي اتأخر")
        assert CLARIFY in combined and combined.endswith("أيوه الشهري")

    def test_after_an_answer_or_a_notice_it_is_a_new_question(self) -> None:
        from services.rag.presenter import MESSAGES_AR, ReplyKind

        answer = msg("assistant", "المرتب يصرف شهرياً.", [{"id": "S1"}])
        notice = msg("assistant", MESSAGES_AR[ReplyKind.NO_SOURCE], [])
        for reply in (answer, notice):
            db = self._db(reply, msg("user", "سؤال"))
            assert chat_svc.clarified_question(db, Mock(id=uuid.uuid4()), "س") is None
        assert (
            chat_svc.clarified_question(self._db(), Mock(id=uuid.uuid4()), "س") is None
        )

    @pytest.mark.anyio
    async def test_follow_up_forbids_another_clarification(self) -> None:
        seen = {}

        async def fake_answer(question, **kwargs):
            seen["question"] = question
            seen.update(kwargs)
            return Mock()

        db = self._db(msg("assistant", CLARIFY, []), msg("user", "مرتبي اتأخر"))
        existing = Conversation(id=uuid.uuid4(), user_id=uuid.uuid4(), type="qa")
        with (
            patch.object(chat_svc, "answer_question", fake_answer),
            patch.object(chat_svc, "present_outcome", return_value=answered()),
        ):
            await ask(
                db,
                user_id=existing.user_id,
                conversation=existing,
                question="أيوه الشهري",
                embedder=Mock(),
                provider=Mock(),
                rag=RAG,
            )
        assert seen["question"].startswith("مرتبي اتأخر")
        assert seen["allow_clarification"] is False
        # Only the client's own words are saved as their message.
        assert [m.content for m in added(db, Message) if m.sender == "user"] == [
            "أيوه الشهري"
        ]

    @pytest.mark.anyio
    async def test_a_new_question_may_ask_once(self) -> None:
        seen = {}

        async def fake_answer(question, **kwargs):
            seen.update(kwargs)
            return Mock()

        with (
            patch.object(chat_svc, "answer_question", fake_answer),
            patch.object(chat_svc, "present_outcome", return_value=answered()),
        ):
            await ask(
                Mock(spec=Session),
                user_id=uuid.uuid4(),
                conversation=None,
                question="س",
                embedder=Mock(),
                provider=Mock(),
                rag=RAG,
            )
        assert seen["allow_clarification"] is True
