"""Meetings, under /client and /lawyer (SCRUM-381, SCRUM-506)."""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Response, status
from services.accounts.live import AccountDeletedError
from services.meetings.service import (
    BookingLimitError,
    MeetingConflictError,
    MeetingError,
    book_meeting,
    cancel_meeting,
)
from sqlalchemy.orm import Session

from app.auth.dependencies import require_client, require_lawyer
from app.auth.ownership import verify_request_ownership
from app.db.models import Meeting, User
from app.db.session import get_db
from app.meetings.schemas import BookMeetingBody, MeetingResponse

client_meetings_router = APIRouter(dependencies=[Depends(require_client)])
lawyer_meetings_router = APIRouter(dependencies=[Depends(require_lawyer)])

MESSAGES_AR = {
    MeetingError.REQUEST_NOT_ACCEPTED: "يمكنك حجز موعد بعد قبول المحامي لطلبك.",
    MeetingError.CASE_CLOSED: "أُغلقت هذه القضية، ولا يمكن حجز موعد جديد لها.",
    MeetingError.LAWYER_UNAVAILABLE: "المحامي غير متاح لحجز مواعيد جديدة حالياً.",
    MeetingError.MEETING_EXISTS: "لهذا الطلب موعد محجوز بالفعل، ولكل طلب موعد واحد.",
    MeetingError.SLOT_TAKEN: "حُجز هذا الموعد للتو. اختر موعداً آخر.",
    MeetingError.CLIENT_BUSY: "لديك موعد آخر في هذا الوقت. اختر موعداً آخر.",
    MeetingError.SLOT_UNAVAILABLE: "هذا الموعد لم يعد متاحاً. اختر موعداً آخر.",
    MeetingError.MEETING_STARTED: "بدأ هذا الموعد بالفعل، ولا يمكن إلغاؤه.",
}
LIMIT_MESSAGE_AR = (
    "وصلت إلى الحد الأقصى لحجز المواعيد لهذا الطلب خلال 24 ساعة. حاول لاحقاً."
)


def meeting_clock() -> datetime:
    """The time now; tests replace it."""
    return datetime.now(UTC)


def _conflict(exc: MeetingConflictError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": exc.code.value,
            "message_ar": MESSAGES_AR[exc.code],
            "retryable": False,
        },
    )


@client_meetings_router.post(
    "/requests/{request_id}/meeting",
    response_model=MeetingResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "This time was already booked for this request"},
        409: {"description": "It can't be booked; `detail.code` says why"},
        429: {"description": "Too many bookings on this request in 24 hours"},
    },
)
def book_client_meeting(
    request_id: uuid.UUID,
    payload: BookMeetingBody,
    response: Response,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
    now: datetime = Depends(meeting_clock),
) -> MeetingResponse:
    """Book a meeting with the lawyer who accepted this request. No approval by
    the lawyer. A request has one meeting; after a cancellation the client can
    book again. Read `docs/meetings.md` for the 409 codes."""
    request = verify_request_ownership(db, request_id, current_user)
    try:
        meeting, created = book_meeting(db, request, payload.starts_at, now=now)
    except MeetingConflictError as exc:
        raise _conflict(exc) from exc
    except BookingLimitError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "booking_limit",
                "message_ar": LIMIT_MESSAGE_AR,
                "retryable": False,
                "retry_after_seconds": exc.retry_after_seconds,
            },
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    if not created:
        response.status_code = status.HTTP_200_OK
    # Read before the commit: a waiting deletion removes the meeting right after.
    result = MeetingResponse.model_validate(meeting)
    db.commit()
    return result


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found"
    )


def _cancel(
    db: Session, meeting_id: uuid.UUID, user: User, now: datetime
) -> MeetingResponse:
    meeting = db.get(Meeting, meeting_id)
    if meeting is None:
        raise _not_found()
    request = verify_request_ownership(db, meeting.request_id, user)
    try:
        meeting = cancel_meeting(db, request, meeting, actor_id=user.id, now=now)
    except MeetingConflictError as exc:
        raise _conflict(exc) from exc
    result = MeetingResponse.model_validate(meeting)
    db.commit()
    return result


CANCEL_RESPONSES = {409: {"description": "`meeting_started`"}}


@client_meetings_router.post(
    "/meetings/{meeting_id}/cancel",
    response_model=MeetingResponse,
    responses=CANCEL_RESPONSES,
)
def cancel_client_meeting(
    meeting_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
    now: datetime = Depends(meeting_clock),
) -> MeetingResponse:
    """Cancel your own meeting until it starts (SCRUM-506). The time is free
    again, and you can book another. Cancelling twice changes nothing."""
    return _cancel(db, meeting_id, current_user, now)


@lawyer_meetings_router.post(
    "/meetings/{meeting_id}/cancel",
    response_model=MeetingResponse,
    responses=CANCEL_RESPONSES,
)
def cancel_lawyer_meeting(
    meeting_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
    now: datetime = Depends(meeting_clock),
) -> MeetingResponse:
    """Cancel a meeting with a client until it starts (SCRUM-506). The client
    can book another time. Cancelling twice changes nothing."""
    try:
        return _cancel(db, meeting_id, current_user, now)
    except AccountDeletedError as exc:  # the client's, not this lawyer's
        raise _not_found() from exc
