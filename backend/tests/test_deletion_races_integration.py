# ruff: noqa: F811 (the imported fixtures)
"""Emailed links, case notes and the intake next to a data deletion (SCRUM-560).

Every call is really committed, on its own connection. ``Calls.meet`` stops one
in the middle until the other waits for its locks, so each race happens every
time.
"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from test_request_limits_and_deletion_integration import (  # noqa: F401 (fixtures)
    LOCKS_INTAKE,
    LOCKS_USER,
    calls,
    engine,
    people,
)
from test_request_send_integration import VALUES, _intake

from app.auth.email_tokens import RESET_PASSWORD, VERIFY_EMAIL, issue_token
from app.db.models import Case, EmailToken, User, Workflow

SECRET = "ملاحظة خاصة عن الموكل"


# --- Emailed links: the deletion locks the user, then their tokens -----------------


def _link(calls, purpose: str) -> tuple[str, str]:
    """(email, unused token) of an unverified client"""
    with Session(calls.engine) as db:
        user = db.get(User, calls.client)
        user.email_verified_at = None
        token = issue_token(db, user, purpose, timedelta(hours=1))
        db.commit()
        return user.email, token


def _email_call(calls, path: str):
    email, token = _link(calls, VERIFY_EMAIL if "verif" in path else RESET_PASSWORD)
    body = {
        "reset-password": {"token": token, "new_password": "another good password"},
        "verify-email": {"token": token},
    }.get(path, {"email": email})
    return lambda: calls.post(calls.client, f"/auth/{path}", body)


def _tokens_left(calls) -> int:
    with Session(calls.engine) as db:
        return db.scalar(
            select(func.count())
            .select_from(EmailToken)
            .where(EmailToken.user_id == calls.client)
        )


@pytest.mark.parametrize(
    "path, at",
    [
        ("reset-password", ("FROM email_tokens", "FOR UPDATE")),
        ("verify-email", ("FROM email_tokens", "FOR UPDATE")),
        ("forgot-password", ("DELETE FROM email_tokens",)),
        ("resend-verification", ("DELETE FROM email_tokens",)),
    ],
)
def test_scrum_560_a_deletion_while_an_emailed_link_is_used(calls, path, at) -> None:
    email_call = _email_call(calls, path)

    used, deletion = calls.meet(
        path, email_call, lambda: calls.delete(calls.client), at=at
    )

    assert deletion.status_code == 200, deletion.text
    assert used.status_code in (200, 202), used.text
    assert _tokens_left(calls) == 0


@pytest.mark.parametrize("path", ["reset-password", "verify-email"])
def test_scrum_560_a_link_used_during_the_deletion(calls, path) -> None:
    deletion, used = calls.meet(
        "delete-data",
        lambda: calls.delete(calls.client),
        _email_call(calls, path),
        at=LOCKS_USER,
    )

    assert deletion.status_code == 200, deletion.text
    unknown = "x" * 43
    same = calls.post(
        calls.client,
        f"/auth/{path}",
        {"token": unknown, "new_password": "another good password"}
        if path == "reset-password"
        else {"token": unknown},
    )
    assert (used.status_code, used.json()) == (same.status_code, same.json())
    assert used.status_code == 400
    assert _tokens_left(calls) == 0


@pytest.mark.parametrize("path", ["forgot-password", "resend-verification"])
def test_scrum_560_a_link_asked_for_during_the_deletion(calls, path) -> None:
    """The answer never tells whether the account exists."""
    deletion, asked = calls.meet(
        "delete-data",
        lambda: calls.delete(calls.client),
        _email_call(calls, path),
        at=LOCKS_USER,
    )

    assert deletion.status_code == 200, deletion.text
    unknown = calls.post(
        calls.client, f"/auth/{path}", {"email": f"{uuid.uuid4()}@example.com"}
    )
    assert (asked.status_code, asked.content) == (202, unknown.content)
    assert _tokens_left(calls) == 0


# --- Case notes: the lawyer writes about the client ---------------------------------


@pytest.fixture
def case(calls) -> uuid.UUID:
    request_id = calls.sent()
    assert calls.act("accept", request_id).status_code == 200
    with Session(calls.engine) as db:
        return db.scalar(select(Case.id).where(Case.request_id == request_id))


def _save_notes(calls, case):
    return calls.http.patch(
        f"/lawyer/cases/{case}/notes",
        json={"notes": SECRET},
        headers={"who": str(calls.lawyer)},
    )


def _notes_left(calls) -> int:
    with calls.engine.connect() as conn:
        return conn.scalar(
            text(
                "SELECT (SELECT count(*) FROM cases WHERE notes = :t) + "
                "(SELECT count(*) FROM audit_events "
                " WHERE before->>'notes' = :t OR after->>'notes' = :t)"
            ),
            {"t": SECRET},
        )


@pytest.mark.parametrize("at", [("UPDATE cases",), ("INSERT INTO audit_events",)])
def test_scrum_560_a_deletion_while_the_lawyer_saves_notes(calls, case, at) -> None:
    """The deletion waits, then deletes the note too."""
    saved, deletion = calls.meet(
        "notes",
        lambda: _save_notes(calls, case),
        lambda: calls.delete(calls.client),
        at=at,
    )

    assert deletion.status_code == 200, deletion.text
    assert saved.status_code == 200, saved.text
    assert saved.json()["notes"] == SECRET
    assert _notes_left(calls) == 0


@pytest.mark.parametrize("at", [LOCKS_USER, ("DELETE FROM cases",)])
def test_scrum_560_notes_saved_during_the_deletion(calls, case, at) -> None:
    """The case is gone, as for any case that doesn't exist."""
    deletion, saved = calls.meet(
        "delete-data",
        lambda: calls.delete(calls.client),
        lambda: _save_notes(calls, case),
        at=at,
    )

    assert deletion.status_code == 200, deletion.text
    assert saved.status_code == 404, saved.text
    assert saved.json() == {"detail": "Case not found"}
    assert _notes_left(calls) == 0


# --- The intake: the deletion locks the client, then their intakes ------------------


@pytest.fixture
def review(calls) -> uuid.UUID:
    """An intake whose summary the client still has to approve."""
    with Session(calls.engine) as db:
        return _intake(db, db.get(User, calls.client), approve=False).id


def _edit(calls, intake):
    return calls.http.patch(
        f"/client/intakes/{intake}/summary",
        json={"fields": {**VALUES, "city": "أسوان"}},
        headers={"who": str(calls.client)},
    )


def _approve(calls, intake):
    return calls.post(
        calls.client,
        f"/client/intakes/{intake}/approve",
        {"fields": VALUES, "confirmed": True},
    )


def _back_to_questions(calls, intake, *, idle_since: str | None = None) -> None:
    with Session(calls.engine) as db:
        run = db.get(Workflow, intake)
        run.status = "running"
        history = [{"at": idle_since}] if idle_since else []
        run.state = {"phase": "INTAKE", "context": {"messages": []}, "history": history}
        db.commit()


def _open_after_days(calls, intake):
    _back_to_questions(calls, intake, idle_since="2026-01-01T00:00:00+00:00")
    return lambda: calls.http.get(
        f"/client/intakes/{intake}", headers={"who": str(calls.client)}
    )


def _first_turn(calls, intake):
    _back_to_questions(calls, intake)
    return lambda: calls.post(
        calls.client, f"/client/intakes/{intake}/turns", {"content": None}
    )


INTAKE_CALLS = {
    "summary": lambda calls, intake: lambda: _edit(calls, intake),
    "approve": lambda calls, intake: lambda: _approve(calls, intake),
    "opened after days": _open_after_days,
    "turns": _first_turn,
}


# Not "turns": it runs on the event loop, where a pause would stop both calls.
@pytest.mark.parametrize("call", ["summary", "approve", "opened after days"])
def test_scrum_560_a_deletion_while_the_intake_changes(calls, review, call) -> None:
    """The deletion waits. (The change may answer 500: what it reads after its
    commit is gone.)"""
    name = str(review) if call == "opened after days" else call

    _, deletion = calls.meet(
        name,
        INTAKE_CALLS[call](calls, review),
        lambda: calls.delete(calls.client),
        at=LOCKS_INTAKE,
    )

    assert deletion.status_code == 200, deletion.text
    with Session(calls.engine) as db:
        assert db.get(Workflow, review) is None


@pytest.mark.parametrize("call", INTAKE_CALLS)
def test_scrum_560_the_intake_changes_during_the_deletion(calls, review, call) -> None:
    deletion, changed = calls.meet(
        "delete-data",
        lambda: calls.delete(calls.client),
        INTAKE_CALLS[call](calls, review),
        at=LOCKS_USER,
    )

    assert deletion.status_code == 200, deletion.text
    assert changed.status_code == 404, changed.text
    assert changed.json() == {"detail": "Intake not found"}
