"""Legal assistant chat endpoint and service (SCRUM-461)."""

import uuid
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from services.rag import chat as chat_svc
from services.rag.chat import RagSettings, ask, reply_text, stored_citations
from services.rag.presenter import AssistantReply, ReplyClaim, ReplyKind
from services.rag.schemas import Citation
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.client.router import get_chat_embedder, get_chat_provider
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
            conversation, reply = await ask(
                db,
                user_id=user_id,
                conversation=None,
                question="ما مهلة الإخطار؟",
                embedder=Mock(),
                provider=Mock(),
                rag=RAG,
            )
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
        existing = Conversation(id=uuid.uuid4(), user_id=uuid.uuid4(), type="qa")
        with (
            patch.object(chat_svc, "answer_question", AsyncMock()),
            patch.object(chat_svc, "present_outcome", return_value=answered()),
        ):
            conversation, _ = await ask(
                db,
                user_id=existing.user_id,
                conversation=existing,
                question="وماذا لو؟",
                embedder=Mock(),
                provider=Mock(),
                rag=RAG,
            )
        assert conversation is existing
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
