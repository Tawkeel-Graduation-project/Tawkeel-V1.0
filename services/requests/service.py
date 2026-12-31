"""Request status transitions with an audit event (SCRUM-346/347/359)."""

import copy
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.orm import Session

from app.db.models import Case, LawyerProfile, Request, User
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.notifications.service import notify
from services.notifications.types import NotificationType, TargetType
from services.requests.states import (
    InvalidRequestTransitionError,
    RequestStatus,
    assert_transition,
)

TRANSITION_ACTIONS: dict[RequestStatus, AuditAction] = {
    RequestStatus.ACCEPTED: AuditAction.REQUEST_ACCEPTED,
    RequestStatus.DECLINED: AuditAction.REQUEST_DECLINED,
    RequestStatus.EXPIRED: AuditAction.REQUEST_EXPIRED,
    RequestStatus.CANCELLED: AuditAction.REQUEST_CANCELLED,
}


def _notify_parties(
    db: Session,
    request: Request,
    target: RequestStatus,
    actor_id: uuid.UUID,
    *,
    by_system: bool,
) -> None:
    """Tell the other party about a status change (SCRUM-571), in the same
    transaction. Every transition comes through here, so the cancel and
    expiry flows (SCRUM-575) notify without more code. The actor is never
    notified about their own action."""
    lawyer = db.scalar(
        select(LawyerProfile.user_id).where(LawyerProfile.id == request.lawyer_id)
    )
    client = request.client_id
    N = NotificationType
    declined = N.REQUEST_LAWYER_UNAVAILABLE if by_system else N.REQUEST_DECLINED
    receivers = {
        RequestStatus.ACCEPTED: [(client, N.REQUEST_ACCEPTED)],
        RequestStatus.DECLINED: [(client, declined)],
        RequestStatus.EXPIRED: [
            (client, N.REQUEST_EXPIRED),
            (lawyer, N.REQUEST_EXPIRED),
        ],
        RequestStatus.CANCELLED: [(lawyer, N.REQUEST_CANCELLED)],
    }
    for user_id, kind in receivers.get(target, []):
        if user_id is not None and user_id != actor_id:
            notify(db, user_id, kind, TargetType.REQUEST, request.id)


def _hold_parties(db: Session, request: Request) -> None:
    """Lock the lawyer's profile and the client's user row before the request.

    Lock order, everywhere: lawyer profile, users, then what belongs to a user:
    emailed and refresh tokens, intake, requests, cases. Deleting an
    account takes the same rows FOR UPDATE, so it and a status change wait for
    each other instead of deadlocking. KEY SHARE is what the notification's and
    the audit event's foreign keys would take later anyway.
    """
    for row in (
        select(LawyerProfile.id).where(LawyerProfile.id == request.lawyer_id),
        select(User.id).where(User.id == request.client_id),
    ):
        db.execute(row.with_for_update(read=True, key_share=True))


def hold_case(db: Session, case: Case) -> Case | None:
    """Before changing a case: keep its client from being deleted until the
    caller commits, so the deletion finds the change too. The case as it is now,
    or None if the client was first: it is gone."""
    request = db.get(Request, case.request_id)
    if request is None:
        return None
    _hold_parties(db, request)
    return db.scalar(
        select(Case).where(Case.id == case.id).execution_options(populate_existing=True)
    )


def transition_request(
    db: Session,
    request: Request,
    target: str,
    actor_id: uuid.UUID,
    *,
    details: dict[str, Any] | None = None,
    by_system: bool = False,
) -> Request:
    """Move `request` to `target`, log it and notify the other party, in the
    caller's transaction.

    The row is re-read under a lock first, so two concurrent decisions (e.g.
    accept and cancel) cannot both pass validation. ``details`` is added to the
    audit event's ``after``; never put user free text in it. ``by_system``: a
    decline by the platform, not the lawyer (``declined_by_system``, and the
    client is told the lawyer is no longer available). The caller commits.

    Raises:
        InvalidRequestTransitionError: the move is not allowed, or the request
            is gone because its client just deleted their data ("deleted").
    """
    _hold_parties(db, request)
    try:
        db.refresh(request, with_for_update=True)
    except InvalidRequestError as exc:  # no such row any more
        raise InvalidRequestTransitionError("deleted", target) from exc
    current = request.status
    assert_transition(current, target)

    request.status = RequestStatus(target).value
    if by_system and request.status == RequestStatus.DECLINED:
        request.declined_by_system = True
    _notify_parties(db, request, RequestStatus(target), actor_id, by_system=by_system)
    log_event(
        db,
        actor_id=actor_id,
        action=TRANSITION_ACTIONS[RequestStatus(target)],
        request_id=request.id,
        before={"status": current},
        after={"status": request.status, **(details or {})},
    )
    return request


# --- Lawyer response (SCRUM-347) ---------------------------------------------

DECLINE_REASON_MAX_LENGTH = 500


CASE_REQUEST_UNIQUE = "cases_request_id_key"


class CaseExistsError(Exception):
    """A case already exists for this request (HTTP 409)."""


class LawyerNotVerifiedError(Exception):
    """An unverified lawyer can't accept a request (HTTP 409); declining and
    reading history still work (SCRUM-550)."""


def _lawyer_is_verified(db: Session, lawyer_id: uuid.UUID) -> bool:
    """Read under FOR SHARE: waits for an unverify in progress (which holds
    the profile FOR UPDATE and declines the lawyer's sent requests)."""
    return bool(
        db.scalar(
            select(LawyerProfile.verified)
            .join(User, LawyerProfile.user_id == User.id)
            .where(LawyerProfile.id == lawyer_id, User.deleted_at.is_(None))
            .with_for_update(read=True, of=LawyerProfile)
        )
    )


def decline_sent_requests(
    db: Session, lawyer_id: uuid.UUID, *, actor_id: uuid.UUID
) -> list[Request]:
    """The lawyer is no longer available (unverified, or deleted their data):
    every request still ``sent`` to them is declined by the system
    (``declined_by_system``), so its client can send the intake to another
    lawyer, or to this one again once they are back. Accepted requests and
    cases are untouched. Audit ``request.declined`` with ``{"reason_given":
    false, "system": true}``, by ``actor_id`` (the admin, or the lawyer
    deleting their data). The caller holds the lawyer's profile FOR UPDATE, so
    no request can be added meanwhile, and commits in the same transaction."""
    sent = (
        Request.lawyer_id == lawyer_id,
        Request.status == RequestStatus.SENT.value,
    )
    # The clients before their requests: see _hold_parties.
    db.execute(
        select(User.id)
        .where(User.id.in_(select(Request.client_id).where(*sent)))
        .with_for_update(read=True, key_share=True)
    )
    pending = list(
        db.scalars(
            select(Request)
            .where(*sent)
            .order_by(Request.created_at, Request.id)
            .with_for_update()
        )
    )
    now = datetime.now(UTC)
    for request in pending:
        transition_request(
            db,
            request,
            RequestStatus.DECLINED,
            actor_id,
            details={"reason_given": False, "system": True},
            by_system=True,  # the client: "request_lawyer_unavailable"
        )
        request.responded_at = now
        request.decline_reason = None
    return pending


def accept_request(db: Session, request: Request, *, actor_id: uuid.UUID) -> Case:
    """The lawyer accepts a ``sent`` request, which opens its case (SCRUM-359).

    The case summary is the request's approved snapshot only. The case is not
    linked to the intake conversation or workflow (``conversations.case_id``
    and ``workflows.case_id`` stay unset), so the lawyer can never reach the
    intake chat or its audit events; the link is case -> request ->
    request.conversation_id. The caller commits; if anything fails, the
    acceptance rolls back with the case.

    Raises:
        LawyerNotVerifiedError: the lawyer is no longer verified (SCRUM-550).
        InvalidRequestTransitionError: the request is no longer ``sent``.
        CaseExistsError: the request already has a case.
    """
    if not _lawyer_is_verified(db, request.lawyer_id):
        raise LawyerNotVerifiedError("Only a verified lawyer can accept requests")
    transition_request(db, request, RequestStatus.ACCEPTED, actor_id)
    request.responded_at = datetime.now(UTC)
    case = Case(
        request_id=request.id,
        lawyer_id=request.lawyer_id,
        status="open",
        summary=copy.deepcopy(request.summary),
    )
    db.add(case)
    try:
        db.flush()
    except IntegrityError as exc:
        if CASE_REQUEST_UNIQUE in str(exc.orig):
            raise CaseExistsError("A case already exists for this request") from exc
        raise
    log_event(
        db,
        actor_id=actor_id,
        action=AuditAction.CASE_CREATED,
        case_id=case.id,
        request_id=request.id,
        after={"status": case.status},
    )
    return case


def decline_request(
    db: Session,
    request: Request,
    reason: str | None,
    *,
    actor_id: uuid.UUID,
) -> Request:
    """The lawyer declines a ``sent`` request, optionally with a reason.

    The reason is shown to the client but kept out of the audit log, which
    only records whether one was given. The caller commits.

    Raises:
        InvalidRequestTransitionError: the request is no longer ``sent``.
    """
    reason = (reason or "").strip() or None
    transition_request(
        db,
        request,
        RequestStatus.DECLINED,
        actor_id,
        details={"reason_given": reason is not None},
    )
    request.responded_at = datetime.now(UTC)
    request.decline_reason = reason
    return request
