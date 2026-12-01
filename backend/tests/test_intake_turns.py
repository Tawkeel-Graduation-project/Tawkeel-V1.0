"""Persisting intake turns and the turns endpoint (SCRUM-248 / 334)."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from services.audit.actions import AuditAction
from services.intake import service as svc
from services.intake.agent import new_intake_state
from services.intake.service import (
    IntakeConflictError,
    IntakeTurnError,
    close_if_abandoned,
    is_abandoned,
    take_turn,
)
from services.llm.providers.mock import MockLLMProvider
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.client.router import get_intake_provider
from app.db.models import Conversation, User
from app.db.session import get_db
from app.main import app

CHAT = [
    {"role": "user", "content": "صاحب العمل فصلني من غير إخطار", "citations": []},
    {"role": "assistant", "content": "وفقاً للمادة 111 من قانون العمل", "citations": []},
]


def run(intake=None, **overrides):
    state = {"phase": "INTAKE", "context": {"messages": CHAT}}
    if intake is not None:
        state["intake"] = intake
    base = dict(
        id=uuid.uuid4(),
        kind="intake",
        status="running",
        conversation_id=uuid.uuid4(),
        case_id=None,
        state=state,
        created_at=datetime.now(UTC),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def opened_intake() -> dict:
    intake = new_intake_state()
    intake["turns"] = [{"role": "agent", "content": "احكِ لي", "field": "facts"}]
    intake["asked"] = {"facts": 1}
    intake["agent_questions"] = 1
    return intake


# --- service ----------------------------------------------------------------


@pytest.mark.anyio
class TestTakeTurn:
    async def test_opening_saves_state_and_audits(self) -> None:
        db = Mock(spec=Session)
        r = run()
        provider = MockLLMProvider(default_response="garbage")
        with (
            patch.object(svc, "get_run", side_effect=[r, r]),
            patch.object(svc, "log_event") as log_event,
        ):
            saved, outcome = await take_turn(
                db, provider, r.id, actor_id=uuid.uuid4(), client_message=None
            )

        assert saved.state["intake"]["turns"][0]["role"] == "agent"
        assert saved.state["context"]["messages"] == CHAT  # snapshot kept
        db.commit.assert_called_once()
        kwargs = log_event.call_args.kwargs
        assert kwargs["action"] == AuditAction.AI_PROPOSAL_GENERATED
        assert kwargs["after"]["kind"] == "intake_turn"
        assert kwargs["after"]["source"] == "template"
        # Audit records what happened, never the client's words.
        assert "فصلني" not in json.dumps(kwargs["after"], ensure_ascii=False)

    async def test_opening_uses_only_the_clients_chat_messages(self) -> None:
        db = Mock(spec=Session)
        r = run()
        provider = MockLLMProvider(default_response="garbage")
        with (
            patch.object(svc, "get_run", side_effect=[r, r]),
            patch.object(svc, "log_event"),
        ):
            await take_turn(
                db, provider, r.id, actor_id=uuid.uuid4(), client_message=None
            )
        user_content = provider.recorded_calls[0][1].content
        assert "<client_message>" in user_content
        client_block = user_content[user_content.index("<client_message>") :]
        assert "فصلني" in client_block
        assert "المادة 111" not in user_content

    async def test_cannot_open_twice(self) -> None:
        r = run(intake=opened_intake())
        with patch.object(svc, "get_run", return_value=r):
            with pytest.raises(IntakeTurnError):
                await take_turn(
                    Mock(spec=Session),
                    MockLLMProvider(),
                    r.id,
                    actor_id=uuid.uuid4(),
                    client_message=None,
                )

    async def test_cannot_answer_before_opening(self) -> None:
        r = run()
        with patch.object(svc, "get_run", return_value=r):
            with pytest.raises(IntakeTurnError):
                await take_turn(
                    Mock(spec=Session),
                    MockLLMProvider(),
                    r.id,
                    actor_id=uuid.uuid4(),
                    client_message="مرحبا",
                )

    @pytest.mark.parametrize(
        "overrides",
        [
            {"status": "completed"},
            {"kind": "case_prep"},
            {"state": {"phase": "SUMMARY_REVIEW"}},
        ],
    )
    async def test_rejects_runs_not_in_intake(self, overrides) -> None:
        r = run(intake=opened_intake(), **overrides)
        with patch.object(svc, "get_run", return_value=r):
            with pytest.raises(IntakeTurnError):
                await take_turn(
                    Mock(spec=Session),
                    MockLLMProvider(),
                    r.id,
                    actor_id=uuid.uuid4(),
                    client_message="x",
                )

    async def test_rejects_completed_intake(self) -> None:
        intake = opened_intake()
        intake["complete"] = True
        r = run(intake=intake)
        with patch.object(svc, "get_run", return_value=r):
            with pytest.raises(IntakeTurnError):
                await take_turn(
                    Mock(spec=Session),
                    MockLLMProvider(),
                    r.id,
                    actor_id=uuid.uuid4(),
                    client_message="x",
                )

    async def test_concurrent_answer_is_a_conflict(self) -> None:
        db = Mock(spec=Session)
        before = run(intake=opened_intake())
        moved_on = opened_intake()
        moved_on["turns"].append({"role": "client", "content": "x", "field": None})
        after = run(intake=moved_on, id=before.id)
        with (
            patch.object(svc, "get_run", side_effect=[before, after]),
            patch.object(svc, "log_event") as log_event,
        ):
            with pytest.raises(IntakeConflictError):
                await take_turn(
                    db,
                    MockLLMProvider(default_response="garbage"),
                    before.id,
                    actor_id=uuid.uuid4(),
                    client_message="القاهرة",
                )
        db.commit.assert_not_called()
        log_event.assert_not_called()


# --- endpoint ---------------------------------------------------------------


@pytest.fixture
def api():
    db = Mock(spec=Session)
    user = User(
        id=uuid.uuid4(), email="c@example.com", role="client", password_hash="h"
    )
    provider = MockLLMProvider(default_response="garbage")
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_intake_provider] = lambda: provider
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, user, db
    finally:
        app.dependency_overrides.clear()


def own(db, user, wf) -> None:
    db.scalar.side_effect = [
        wf,
        Conversation(id=wf.conversation_id, user_id=user.id, type="qa"),
    ]


class TestTurnsEndpoint:
    def test_opening_returns_first_question_and_fields(self, api) -> None:
        client, user, db = api
        wf = run()
        own(db, user, wf)
        opened = run(intake=opened_intake(), id=wf.id)
        with patch(
            "app.client.router.take_turn",
            return_value=(opened, SimpleNamespace()),
        ) as take:
            resp = client.post(f"/client/intakes/{wf.id}/turns", json={"content": None})

        assert resp.status_code == 200
        data = resp.json()
        assert data["turns"][0] == {
            "role": "agent",
            "content": "احكِ لي",
            "field": "facts",
        }
        assert data["fields"]["city"] == {"status": "missing", "value": None}
        assert data["complete"] is False
        assert take.call_args.kwargs["client_message"] is None

    def test_turn_error_is_409(self, api) -> None:
        client, user, db = api
        wf = run()
        own(db, user, wf)
        with patch(
            "app.client.router.take_turn", side_effect=IntakeTurnError("complete")
        ):
            resp = client.post(f"/client/intakes/{wf.id}/turns", json={"content": "x"})
        assert resp.status_code == 409

    def test_empty_answer_is_422(self, api) -> None:
        client, _, _ = api
        resp = client.post(
            f"/client/intakes/{uuid.uuid4()}/turns", json={"content": ""}
        )
        assert resp.status_code == 422

    def test_other_clients_intake_is_403(self, api) -> None:
        client, _, db = api
        wf = run()
        db.scalar.side_effect = [
            wf,
            Conversation(id=wf.conversation_id, user_id=uuid.uuid4(), type="qa"),
        ]
        with patch("app.client.router.take_turn") as take:
            resp = client.post(f"/client/intakes/{wf.id}/turns", json={"content": "x"})
        assert resp.status_code == 403
        take.assert_not_called()

    def test_get_includes_intake_progress(self, api) -> None:
        client, user, db = api
        wf = run(intake=opened_intake())
        own(db, user, wf)
        data = client.get(f"/client/intakes/{wf.id}").json()
        assert data["turns"][0]["field"] == "facts"
        assert set(data["fields"]) >= {"facts", "niche", "budget", "preferred_times"}


# --- abandonment (SCRUM-337) -------------------------------------------------

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
DAY = timedelta(hours=24)


def idle_intake(hours: float, *, facts: str | None = "فصلني صاحب العمل") -> dict:
    intake = opened_intake()
    at = (NOW - timedelta(hours=hours)).isoformat()
    intake["turns"] = [
        {"role": "agent", "content": "احكِ لي", "field": "facts", "at": at}
    ]
    if facts:
        intake["fields"]["facts"] = {"status": "provided", "value": facts}
    return intake


class TestIsAbandoned:
    def test_idle_past_the_limit(self) -> None:
        assert is_abandoned(run(intake=idle_intake(25)), after=DAY, now=NOW)

    def test_exactly_at_the_limit_counts(self) -> None:
        assert is_abandoned(run(intake=idle_intake(24)), after=DAY, now=NOW)

    def test_recent_activity_is_not_abandoned(self) -> None:
        assert not is_abandoned(run(intake=idle_intake(23)), after=DAY, now=NOW)

    def test_falls_back_to_when_intake_opened(self) -> None:
        r = run()  # no turns yet: the client never answered the first question
        r.state["history"] = [
            {"from": "pending", "to": "running", "at": (NOW - 2 * DAY).isoformat()}
        ]
        assert is_abandoned(r, after=DAY, now=NOW)

    def test_unknown_activity_time_is_never_abandoned(self) -> None:
        assert not is_abandoned(run(intake=opened_intake()), after=DAY, now=NOW)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"status": "awaiting_approval"},
            {"status": "failed"},
            {"kind": "case_prep"},
        ],
    )
    def test_only_open_intakes_can_be_abandoned(self, overrides) -> None:
        r = run(intake=idle_intake(48), **overrides)
        assert not is_abandoned(r, after=DAY, now=NOW)

    def test_completed_intake_is_not_abandoned(self) -> None:
        intake = idle_intake(48)
        intake["complete"] = True
        assert not is_abandoned(run(intake=intake), after=DAY, now=NOW)


class TestCloseIfAbandoned:
    def _close(self, r, db=None):
        db = db or Mock(spec=Session)
        with (
            patch.object(svc, "get_run", return_value=r),
            patch.object(svc, "log_event") as log_event,
            patch("services.workflows.service.log_event"),
        ):
            out = close_if_abandoned(db, r, actor_id=uuid.uuid4(), after=DAY, now=NOW)
        return out, db, log_event

    def test_with_facts_moves_to_summary_review(self) -> None:
        out, db, log_event = self._close(run(intake=idle_intake(30)))

        assert out.status == "awaiting_approval"
        assert out.state["phase"] == "SUMMARY_REVIEW"
        intake = out.state["intake"]
        assert intake["complete"] is True
        assert intake["exit_reason"] == "abandoned"
        assert intake["fields"]["city"]["status"] == "not_provided"
        db.commit.assert_called_once()
        kwargs = log_event.call_args.kwargs
        assert kwargs["action"] == AuditAction.INTAKE_ABANDONED
        assert kwargs["after"]["usable"] is True
        assert kwargs["after"]["after_hours"] == 24
        assert "فصلني" not in json.dumps(kwargs["after"], ensure_ascii=False)

    def test_without_facts_is_marked_failed(self) -> None:
        out, db, log_event = self._close(run(intake=idle_intake(30, facts=None)))

        assert out.status == "failed"
        assert out.state["phase"] == "INTAKE"
        assert out.state["intake"]["complete"] is False
        assert out.state["intake"]["exit_reason"] == "abandoned"
        assert log_event.call_args.kwargs["after"]["usable"] is False
        db.commit.assert_called_once()

    def test_active_intake_is_left_alone(self) -> None:
        r = run(intake=idle_intake(1))
        out, db, log_event = self._close(r)
        assert out is r
        assert out.status == "running"
        db.commit.assert_not_called()
        log_event.assert_not_called()

    def test_answer_saved_meanwhile_wins(self) -> None:
        stale = run(intake=idle_intake(30))
        fresh = run(intake=idle_intake(0), id=stale.id)
        db = Mock(spec=Session)
        with patch.object(svc, "get_run", return_value=fresh):
            out = close_if_abandoned(
                db, stale, actor_id=uuid.uuid4(), after=DAY, now=NOW
            )
        assert out is fresh and out.status == "running"
        db.rollback.assert_called_once()
        db.commit.assert_not_called()


class TestAbandonedEndpoints:
    def test_get_closes_an_abandoned_intake(self, api) -> None:
        client, user, db = api
        wf = run(intake=idle_intake(24 * 3))
        own(db, user, wf)
        with patch.object(svc, "get_run", return_value=wf):
            data = client.get(f"/client/intakes/{wf.id}").json()
        assert data["complete"] is True
        assert data["exit_reason"] == "abandoned"
        assert data["phase"] == "SUMMARY_REVIEW"
        assert data["turns"][-1]["content"].startswith("انتهت جلسة الأسئلة")

    def test_late_answer_is_refused_with_409(self, api) -> None:
        client, user, db = api
        wf = run(intake=idle_intake(24 * 3))
        own(db, user, wf)
        with (
            patch.object(svc, "get_run", return_value=wf),
            patch("app.client.router.take_turn") as take,
        ):
            resp = client.post(f"/client/intakes/{wf.id}/turns", json={"content": "x"})
        assert resp.status_code == 409
        assert "inactivity" in resp.json()["detail"]
        take.assert_not_called()

    def test_turn_uses_the_configured_question_cap(self, api) -> None:
        client, user, db = api
        wf = run(intake=opened_intake())
        own(db, user, wf)
        with patch(
            "app.client.router.take_turn",
            return_value=(wf, SimpleNamespace()),
        ) as take:
            client.post(f"/client/intakes/{wf.id}/turns", json={"content": "x"})
        assert take.call_args.kwargs["max_questions"] == 15
