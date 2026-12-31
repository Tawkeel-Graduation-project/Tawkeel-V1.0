"""Book and cancel a meeting on an accepted request (SCRUM-381, SCRUM-506).

Every change locks, in the order of ``services.requests.service``: the lawyer's
profile, the client's user row, then the request. The profile and the client are
locked FOR NO KEY UPDATE: two bookings of one lawyer, or of one client, run one
after the other, and so do a booking and a change of the lawyer's hours, an
unverify or a deletion (all FOR UPDATE). Nobody else has to wait.

The exclusion constraints on ``meetings`` are the last line of defence. Alone
they would also be safe, but two bookings at once could then end in a deadlock.

Nothing here commits: the caller commits once, so the meeting, its audit event
and the other party's notification are saved together.
"""

import math
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.orm import Session

from app.db.models import AvailabilitySlot, Case, LawyerProfile, Meeting, Request, User
from services.accounts.live import AccountDeletedError
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.availability.service import upcoming_blocks_by_lawyer
from services.availability.slots import WeeklySlot
from services.meetings.slots import MEETING_LENGTH, OpenSlot, open_slots
from services.notifications.service import notify
from services.notifications.templates import meeting_time_param
from services.notifications.types import NotificationType, TargetType
from services.requests.states import RequestStatus

BOOKED, CANCELLED = "booked", "cancelled"
MAX_BOOKINGS = 5  # per request in LIMIT_WINDOW, cancelled ones included
LIMIT_WINDOW = timedelta(hours=24)


class MeetingError(StrEnum):
    """Why a meeting can't be booked or cancelled (HTTP 409)."""

    REQUEST_NOT_ACCEPTED = "request_not_accepted"
    CASE_CLOSED = "case_closed"
    LAWYER_UNAVAILABLE = "lawyer_unavailable"
    MEETING_EXISTS = "meeting_exists"
    SLOT_TAKEN = "slot_taken"
    CLIENT_BUSY = "client_busy"
    SLOT_UNAVAILABLE = "slot_unavailable"
    MEETING_STARTED = "meeting_started"


# The same answer if a constraint ever has to refuse it.
_CONSTRAINTS = {
    "ex_meetings_lawyer": MeetingError.SLOT_TAKEN,
    "ex_meetings_client": MeetingError.CLIENT_BUSY,
    "uq_meetings_booked_request": MeetingError.MEETING_EXISTS,
}


class MeetingConflictError(Exception):
    def __init__(self, code: MeetingError) -> None:
        super().__init__(code.value)
        self.code = code


class BookingLimitError(Exception):
    """Too many bookings on this request in ``LIMIT_WINDOW`` (HTTP 429)."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"retry after {retry_after_seconds} s")
        self.retry_after_seconds = retry_after_seconds


def _naive(value: datetime) -> datetime:
    """As the columns store it."""
    return value.astimezone(UTC).replace(tzinfo=None)


def _hold(db: Session, request: Request) -> LawyerProfile:
    """Lock what a meeting depends on. AccountDeletedError if the client just
    deleted their data."""
    profile = db.scalar(
        select(LawyerProfile)
        .where(LawyerProfile.id == request.lawyer_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    client = db.scalar(
        select(User.id)
        .where(User.id == request.client_id, User.deleted_at.is_(None))
        .with_for_update(key_share=True)
    )
    if client is None:
        raise AccountDeletedError
    try:
        db.refresh(request, with_for_update=True)
    except InvalidRequestError as exc:  # no such row any more
        raise AccountDeletedError from exc
    return profile


def _booked(db: Session, request: Request, now: datetime) -> list[Meeting]:
    """Upcoming and current meetings of the request's lawyer or client."""
    return list(
        db.scalars(
            select(Meeting).where(
                Meeting.status == BOOKED,
                Meeting.ends_at > _naive(now),
                or_(
                    Meeting.lawyer_id == request.lawyer_id,
                    Meeting.client_id == request.client_id,
                ),
            )
        )
    )


def open_slots_for(db: Session, request: Request, *, now: datetime) -> list[OpenSlot]:
    """The times this request's client can book with its lawyer, soonest first:
    the lawyer's hours without time off and without either one's meetings. For
    the list the client picks from (SCRUM-380). It reserves nothing."""
    weekly = db.scalars(
        select(AvailabilitySlot).where(AvailabilitySlot.lawyer_id == request.lawyer_id)
    )
    time_off = upcoming_blocks_by_lawyer(db, [request.lawyer_id], now)
    return open_slots(
        [WeeklySlot(s.weekday, s.start_time, s.end_time) for s in weekly],
        time_off[request.lawyer_id],
        [
            (m.starts_at.replace(tzinfo=UTC), m.ends_at.replace(tzinfo=UTC))
            for m in _booked(db, request, now)
        ],
        now=now,
    )


def _check_limit(db: Session, request: Request, now: datetime) -> None:
    """The caller holds the request, so two bookings can't both be the last."""
    blocking = db.scalar(
        select(Meeting.created_at)
        .where(Meeting.request_id == request.id)
        .order_by(Meeting.created_at.desc())
        .offset(MAX_BOOKINGS - 1)
        .limit(1)
    )
    if blocking is None:
        return
    wait = (blocking + LIMIT_WINDOW - _naive(now)).total_seconds()
    if wait > 0:
        raise BookingLimitError(math.ceil(wait))


def _check_slot(
    db: Session, request: Request, starts_at: datetime, now: datetime
) -> None:
    if any(s.starts_at == starts_at for s in open_slots_for(db, request, now=now)):
        return
    start = _naive(starts_at)
    for meeting in _booked(db, request, now):
        if meeting.starts_at < start + MEETING_LENGTH and start < meeting.ends_at:
            raise MeetingConflictError(
                MeetingError.SLOT_TAKEN
                if meeting.lawyer_id == request.lawyer_id
                else MeetingError.CLIENT_BUSY
            )
    raise MeetingConflictError(MeetingError.SLOT_UNAVAILABLE)


def _iso(value: datetime) -> str:
    return value.isoformat() + "Z"


def _record(
    db: Session, meeting: Meeting, action: AuditAction, actor_id: uuid.UUID
) -> None:
    log_event(
        db,
        actor_id=actor_id,
        action=action,
        request_id=meeting.request_id,
        before={"status": BOOKED} if action is AuditAction.MEETING_CANCELLED else None,
        after={
            "meeting_id": str(meeting.id),
            "status": meeting.status,
            "starts_at": _iso(meeting.starts_at),
            "ends_at": _iso(meeting.ends_at),
        },
    )


def _tell(
    db: Session,
    meeting: Meeting,
    type_: NotificationType,
    user_id: uuid.UUID,
    *,
    link: bool = True,
) -> None:
    notify(
        db,
        user_id,
        type_,
        TargetType.REQUEST,
        meeting.request_id if link else None,
        {"starts_at": meeting_time_param(meeting.starts_at)},
    )


def book_meeting(
    db: Session, request: Request, starts_at: datetime, *, now: datetime
) -> tuple[Meeting, bool]:
    """Book ``starts_at`` for the request's client; (meeting, is it new). The
    same booking sent again returns the meeting there is.

    Raises:
        MeetingConflictError: it can't be booked; see ``MeetingError``.
        BookingLimitError: too many bookings on this request in 24 hours.
        AccountDeletedError: the client just deleted their data.
    """
    profile = _hold(db, request)
    current = db.scalar(
        select(Meeting).where(
            Meeting.request_id == request.id, Meeting.status == BOOKED
        )
    )
    if current is not None:
        if current.starts_at == _naive(starts_at):
            return current, False
        raise MeetingConflictError(MeetingError.MEETING_EXISTS)
    if request.status != RequestStatus.ACCEPTED:
        raise MeetingConflictError(MeetingError.REQUEST_NOT_ACCEPTED)
    # None: accepted before cases existed (SCRUM-359).
    case_status = db.scalar(select(Case.status).where(Case.request_id == request.id))
    if case_status not in (None, "open"):
        raise MeetingConflictError(MeetingError.CASE_CLOSED)
    if not profile.verified:  # also a deleted lawyer
        raise MeetingConflictError(MeetingError.LAWYER_UNAVAILABLE)
    _check_limit(db, request, now)
    _check_slot(db, request, starts_at, now)

    meeting = Meeting(
        request_id=request.id,
        client_id=request.client_id,
        lawyer_id=request.lawyer_id,
        starts_at=_naive(starts_at),
        ends_at=_naive(starts_at) + MEETING_LENGTH,
        status=BOOKED,
        created_at=_naive(now),  # the limit uses the same clock
    )
    db.add(meeting)
    try:
        db.flush()
    except IntegrityError as exc:
        code = _CONSTRAINTS.get(exc.orig.diag.constraint_name)
        if code is None:
            raise
        raise MeetingConflictError(code) from exc
    _record(db, meeting, AuditAction.MEETING_BOOKED, request.client_id)
    _tell(db, meeting, NotificationType.MEETING_BOOKED, profile.user_id)
    return meeting, True


def _cancel(
    db: Session, meeting: Meeting, *, actor_id: uuid.UUID, tell: uuid.UUID
) -> None:
    meeting.status = CANCELLED
    _record(db, meeting, AuditAction.MEETING_CANCELLED, actor_id)
    _tell(db, meeting, NotificationType.MEETING_CANCELLED, tell)


def cancel_meeting(
    db: Session,
    request: Request,
    meeting: Meeting,
    *,
    actor_id: uuid.UUID,
    now: datetime,
) -> Meeting:
    """``actor_id``, the client or the lawyer, cancels the request's meeting,
    until it starts. The time is free again at once, and the client can book
    again. Cancelling twice changes nothing.

    Raises:
        MeetingConflictError: it has started.
        AccountDeletedError: the client just deleted their data, and the
            meeting with it.
    """
    profile = _hold(db, request)
    db.refresh(meeting)
    if meeting.status == CANCELLED:
        return meeting
    if meeting.starts_at <= _naive(now):
        raise MeetingConflictError(MeetingError.MEETING_STARTED)
    other = profile.user_id if actor_id == request.client_id else request.client_id
    _cancel(db, meeting, actor_id=actor_id, tell=other)
    return meeting


def hold_lawyers_of_client(db: Session, client_id: uuid.UUID) -> None:
    """Before a client's user row is locked to delete their data: the lawyers
    who may have to be told, in the lock order above. Every lawyer with an
    accepted request, so also one whose booking is being saved right now."""
    db.execute(
        select(LawyerProfile.id)
        .where(
            LawyerProfile.id.in_(
                select(Request.lawyer_id).where(
                    Request.client_id == client_id,
                    Request.status == RequestStatus.ACCEPTED,
                )
            )
        )
        .with_for_update(read=True, key_share=True)
    )


def tell_lawyers_of_deleted_client(
    db: Session, client_id: uuid.UUID, *, now: datetime
) -> None:
    """The meetings are about to be deleted with the client's requests. Each
    lawyer hears the time of theirs and nothing about the client."""
    rows = db.execute(
        select(Meeting, LawyerProfile.user_id)
        .join(LawyerProfile, LawyerProfile.id == Meeting.lawyer_id)
        .where(
            Meeting.client_id == client_id,
            Meeting.status == BOOKED,
            Meeting.ends_at > _naive(now),
        )
    )
    for meeting, lawyer_user_id in rows.all():
        _tell(
            db, meeting, NotificationType.MEETING_CANCELLED, lawyer_user_id, link=False
        )


def cancel_meetings_of_deleted_lawyer(
    db: Session, profile: LawyerProfile, *, now: datetime
) -> int:
    """Cancel what has not started and tell the clients; how many. The caller
    holds the profile and the clients."""
    meetings = db.scalars(
        select(Meeting).where(
            Meeting.lawyer_id == profile.id,
            Meeting.status == BOOKED,
            Meeting.starts_at > _naive(now),
        )
    ).all()
    for meeting in meetings:
        _cancel(db, meeting, actor_id=profile.user_id, tell=meeting.client_id)
    return len(meetings)


def meetings_by_request(
    db: Session, request_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, Meeting]:
    """Request id -> its booked meeting, or else the last cancelled one."""
    ids = set(request_ids)
    if not ids:
        return {}
    meetings = db.scalars(
        select(Meeting)
        .where(Meeting.request_id.in_(ids))
        .order_by(Meeting.status == BOOKED, Meeting.created_at, Meeting.id)
    )
    return {m.request_id: m for m in meetings}  # the last one wins
