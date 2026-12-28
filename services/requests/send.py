"""Send an approved intake summary to a lawyer (SCRUM-344 / SCRUM-252).

A ``requests`` row is created only here. The summary is always the frozen
snapshot from ``get_approved_summary``; the browser never sends it. Nothing
here commits: the caller commits once, so the request, its consent row and its
audit event land together or not at all.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import LawyerProfile, Request, User
from services.accounts.demo import same_side_as_client
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.intake.fields import FieldStatus, IntakeField
from services.intake.summary import SummaryNotApprovedError, get_approved_summary
from services.legal.consent import record_consent
from services.legal.registry import SHARE_SUMMARY, check_current
from services.notifications.service import notify
from services.notifications.types import NotificationType, TargetType
from services.requests.states import RequestStatus
from services.workflows.service import get_run

ACTIVE_STATUSES = frozenset({RequestStatus.SENT, RequestStatus.ACCEPTED})
ACTIVE_INDEX = "uq_requests_active_intake"


class SendError(Exception):
    """Base class for send errors."""


class SendConflictError(SendError):
    """The intake can't be sent right now (HTTP 409)."""


class LawyerUnavailableError(SendError):
    """The lawyer doesn't exist or isn't verified (HTTP 404)."""


def list_verified_lawyers(
    db: Session, client_id: uuid.UUID
) -> list[tuple[LawyerProfile, User]]:
    """The verified lawyers this client may choose, with their user rows, by
    name. Real clients never see an invented (``.test``) lawyer, and demo
    clients see only demo lawyers (SCRUM-443). Unverified and deleted accounts
    are never listed (deletion also clears ``verified``; the ``deleted_at``
    check does not rely on that)."""
    stmt = (
        select(LawyerProfile, User)
        .join(User, LawyerProfile.user_id == User.id)
        .where(
            LawyerProfile.verified.is_(True),
            User.deleted_at.is_(None),
            same_side_as_client(client_id),
        )
        .order_by(User.full_name, LawyerProfile.id)
    )
    return [(profile, user) for profile, user in db.execute(stmt).all()]


def intake_requests(db: Session, intake_id: uuid.UUID) -> list[Request]:
    """Every request sent from this intake, oldest first (the last is the latest)."""
    stmt = (
        select(Request)
        .where(Request.intake_id == intake_id)
        .order_by(Request.created_at, Request.id)
    )
    return list(db.scalars(stmt).all())


@dataclass(frozen=True)
class LawyerCard:
    """A lawyer as a client sees them on a request or case (SCRUM-550): the
    current name and badge. A deleted lawyer: no name, not verified."""

    name: str | None
    verified: bool


UNKNOWN_LAWYER = LawyerCard(name=None, verified=False)


def lawyer_cards(
    db: Session, lawyer_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, LawyerCard]:
    """Lawyer profile id -> the lawyer's current name and verified badge."""
    ids = set(lawyer_ids)
    if not ids:
        return {}
    stmt = (
        select(
            LawyerProfile.id, LawyerProfile.verified, User.full_name, User.deleted_at
        )
        .join(User, LawyerProfile.user_id == User.id)
        .where(LawyerProfile.id.in_(ids))
    )
    return {
        profile_id: UNKNOWN_LAWYER
        if deleted_at is not None
        else LawyerCard(name=name, verified=bool(verified))
        for profile_id, verified, name, deleted_at in db.execute(stmt).all()
    }


def send_request(
    db: Session,
    intake_id: uuid.UUID,
    lawyer_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    share_summary_version: str | None = None,
) -> Request:
    """Create a ``sent`` request carrying the approved summary snapshot.

    The intake row is locked first, so two concurrent sends for one intake run
    one after the other and the second sees the first; the partial unique index
    is the last line of defence.

    Raises:
        SendConflictError: summary not approved, the latest request is still
            sent/accepted, or this lawyer already declined this intake.
        LawyerUnavailableError: unknown or unverified lawyer, or an invented
            lawyer for a real client or the reverse (never listed for them).
        StaleVersionError: ``share_summary_version`` is not the current one
            (None means the current one).
    """
    check_current(SHARE_SUMMARY, share_summary_version)  # before any change
    run = get_run(db, intake_id, lock=True)
    try:
        snapshot = get_approved_summary(run)
    except SummaryNotApprovedError as exc:
        raise SendConflictError("The summary has not been approved") from exc

    # Checked here, not only by the lists: unverified, deleted or anonymized
    # lawyers can never receive a request (SCRUM-550).
    lawyer = db.scalar(
        select(LawyerProfile)
        .join(User, LawyerProfile.user_id == User.id)
        .where(
            LawyerProfile.id == lawyer_id,
            LawyerProfile.verified.is_(True),
            User.deleted_at.is_(None),
            same_side_as_client(actor_id),
        )
        # FOR SHARE, as accept does: waits for an unverify in progress, so it
        # can't miss the request this send is about to add.
        .with_for_update(read=True, of=LawyerProfile)
    )
    if lawyer is None:
        raise LawyerUnavailableError("Lawyer not found")

    history = intake_requests(db, run.id)
    if history and history[-1].status in ACTIVE_STATUSES:
        raise SendConflictError("This intake already has an active request")
    # A system decline (the lawyer was unavailable) doesn't count (SCRUM-550).
    if any(
        r.lawyer_id == lawyer.id
        and r.status == RequestStatus.DECLINED
        and not r.declined_by_system
        for r in history
    ):
        raise SendConflictError("This lawyer already declined this request")

    niche = snapshot["fields"].get(IntakeField.NICHE.value) or {}
    approved_at = datetime.fromisoformat(snapshot["approved_at"])
    request = Request(
        client_id=actor_id,
        lawyer_id=lawyer.id,
        conversation_id=run.conversation_id,
        intake_id=run.id,
        niche=(
            niche.get("value")
            if niche.get("status") == FieldStatus.PROVIDED.value
            else None
        ),
        summary=snapshot,
        status=RequestStatus.SENT.value,
        # The column is naive UTC, like the rest of the schema.
        client_confirmed_at=approved_at.astimezone(UTC).replace(tzinfo=None),
    )
    db.add(request)
    try:
        db.flush()
    except IntegrityError as exc:
        if ACTIVE_INDEX in str(exc.orig):
            raise SendConflictError(
                "This intake already has an active request"
            ) from exc
        raise

    consent = record_consent(
        db, actor_id, SHARE_SUMMARY, share_summary_version, request_id=request.id
    )
    log_event(
        db,
        actor_id=actor_id,
        action=AuditAction.REQUEST_CREATED,
        request_id=request.id,
        workflow_id=run.id,
        after={
            "status": request.status,
            "lawyer_id": str(lawyer.id),
            "intake_id": str(run.id),
            "consent_id": str(consent.id),
        },
    )
    # SCRUM-571: the lawyer sees it in their notifications (no client name
    # until they accept).
    notify(
        db,
        lawyer.user_id,
        NotificationType.REQUEST_RECEIVED,
        TargetType.REQUEST,
        request.id,
    )
    return request
