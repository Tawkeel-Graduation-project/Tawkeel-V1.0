"""Credits without a database (SCRUM-542): subjects, the 402 shape, the
Idempotency-Key header, and when a question's credit is kept or given back."""

import uuid
from datetime import UTC, datetime
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from services.credits.service import (
    Charge,
    CreditsExhaustedError,
    Policy,
    Subject,
    resets_at,
)

from app.credits.charging import QuestionCharge, exhausted, idempotency_key
from app.main import app


def test_a_subject_is_a_user_or_a_guest() -> None:
    assert not Subject.user(uuid.uuid4()).is_guest
    assert Subject.guest("guest:abc").is_guest
    for bad in ({}, {"user_id": uuid.uuid4(), "guest_session_id": "g"}):
        with pytest.raises(ValueError):
            Subject(**bad)
    with pytest.raises(ValueError):
        Subject.guest("g" * 65)


def test_the_defaults_are_30_a_month_and_3_per_guest() -> None:
    assert Policy.from_settings() == Policy(monthly=30, guest=3)


def test_resets_at_is_the_next_cairo_month() -> None:
    now = datetime(2026, 12, 18, tzinfo=UTC)
    # Midnight Jan 1 in Cairo is 22:00 UTC on Dec 31.
    assert resets_at(Subject.user(uuid.uuid4()), now) == datetime(
        2026, 12, 31, 22, tzinfo=UTC
    )
    assert resets_at(Subject.guest("g"), now) is None


def test_the_402_shape() -> None:
    account = exhausted(
        CreditsExhaustedError(
            Subject.user(uuid.uuid4()), datetime(2026, 12, 31, 22, tzinfo=UTC)
        )
    )
    assert account.status_code == 402
    assert account.detail == {
        "code": "credits_exhausted",
        "message_ar": account.detail["message_ar"],
        "retryable": False,
        "login_required": False,
        "resets_at": "2026-12-31T22:00:00Z",
    }
    guest = exhausted(CreditsExhaustedError(Subject.guest("g"), None)).detail
    assert (guest["login_required"], guest["resets_at"]) == (True, None)
    assert guest["message_ar"] != account.detail["message_ar"]


def test_the_idempotency_key_is_a_uuid_or_generated() -> None:
    key = str(uuid.uuid4())
    assert idempotency_key(key.upper()) == key
    assert uuid.UUID(idempotency_key(None))
    assert idempotency_key(None) != idempotency_key(None)
    with pytest.raises(HTTPException) as caught:
        idempotency_key("1234")
    assert caught.value.status_code == 422
    assert caught.value.detail["code"] == "invalid_idempotency_key"


def _charge(balance: int = 4, replayed: bool = False):
    db = Mock()
    charge = QuestionCharge(db, Subject.user(uuid.uuid4()), "k")
    consume = patch(
        "app.credits.charging.consume_credit",
        return_value=Charge(balance=balance, replayed=replayed),
    )
    refund = patch("app.credits.charging.refund_credit", return_value=balance + 1)
    return charge, db, consume, refund


@pytest.mark.parametrize(
    ("kind", "refunded"),
    [
        ("answered", False),
        ("no_source", False),
        ("clarification", True),
        ("invalid_question", True),
        ("temporarily_unavailable", True),
        ("answer_failed", True),
        (None, True),  # an exception or a disconnect
    ],
)
def test_only_an_answer_keeps_the_credit(kind, refunded) -> None:
    charge, db, consume, refund = _charge()
    with consume, refund as refund_mock:
        assert charge.charge() == 4
        left = charge.settle(kind)
        assert charge.settle(kind) == left  # settling twice changes nothing
    assert refund_mock.called is refunded
    assert left == (5 if refunded else 4)


def test_a_replay_is_409_and_never_refunded() -> None:
    charge, db, consume, refund = _charge(replayed=True)
    with consume, refund as refund_mock, pytest.raises(HTTPException) as caught:
        charge.charge()
    assert caught.value.status_code == 409
    assert caught.value.detail["code"] == "duplicate_request"
    charge.settle(None)
    assert not refund_mock.called


def test_running_out_commits_and_is_402() -> None:
    db = Mock()
    charge = QuestionCharge(db, Subject.user(uuid.uuid4()), "k")
    error = CreditsExhaustedError(charge.subject, None)
    with (
        patch("app.credits.charging.consume_credit", side_effect=error),
        pytest.raises(HTTPException) as caught,
    ):
        charge.charge()
    assert caught.value.status_code == 402
    db.commit.assert_called_once()  # keeps a new account / the month's grant


def test_a_failed_refund_never_breaks_the_reply() -> None:
    charge, db, consume, _ = _charge()
    with (
        consume,
        patch("app.credits.charging.refund_credit", side_effect=RuntimeError),
    ):
        charge.charge()
        assert charge.settle(None) == 4
    db.rollback.assert_called()


def test_unlimited_writes_nothing() -> None:
    charge = QuestionCharge(None, None, "k")
    assert charge.charge() is None
    assert charge.settle(None) is None


@pytest.mark.parametrize("path", ["/credits", "/credits/ledger"])
def test_anonymous_is_401(path) -> None:
    assert TestClient(app).get(path).status_code == 401
