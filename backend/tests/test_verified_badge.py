"""The verified badge without a database (SCRUM-550): field defaults, the
intake's request mapping, and the accept guard."""

import uuid
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from services.requests.send import UNKNOWN_LAWYER, LawyerCard
from services.requests.service import LawyerNotVerifiedError, accept_request

from app.client.schemas import (
    ClientCaseResponse,
    ClientLawyerResponse,
    ClientRequestResponse,
    IntakeRequestResponse,
)
from app.db.models import Request


def _request(lawyer_id: uuid.UUID) -> Request:
    return Request(
        id=uuid.uuid4(),
        lawyer_id=lawyer_id,
        status="sent",
        created_at=datetime(2026, 12, 18, tzinfo=UTC),
    )


def test_the_badge_defaults_are_safe() -> None:
    # A listed lawyer's badge is always set (SCRUM-551); on requests and cases
    # it comes from the current status, and is false until it is.
    assert ClientLawyerResponse.model_fields["verified"].is_required()
    assert ClientRequestResponse.model_fields["lawyer_verified"].default is False
    assert ClientCaseResponse.model_fields["lawyer_verified"].default is False
    assert IntakeRequestResponse.model_fields["lawyer_verified"].default is False


def test_an_intake_request_carries_the_current_card() -> None:
    lawyer_id = uuid.uuid4()
    item = IntakeRequestResponse.of(_request(lawyer_id), LawyerCard("أ. منى", True))
    assert (item.lawyer_name, item.lawyer_verified) == ("أ. منى", True)
    gone = IntakeRequestResponse.of(_request(lawyer_id), UNKNOWN_LAWYER)
    assert (gone.lawyer_name, gone.lawyer_verified) == (None, False)


def test_an_unverified_lawyer_cannot_accept() -> None:
    db = Mock()
    db.scalar.return_value = False  # the profile isn't verified (or is deleted)
    request = _request(uuid.uuid4())
    with pytest.raises(LawyerNotVerifiedError):
        accept_request(db, request, actor_id=uuid.uuid4())
    db.refresh.assert_not_called()  # refused before the request is touched
    assert request.status == "sent"
    db.add.assert_not_called()
