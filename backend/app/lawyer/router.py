"""FastAPI router for lawyer endpoints with strict RBAC and ownership isolation."""

import uuid
from collections.abc import Sequence
from datetime import datetime
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi import Request as HTTPRequest
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.availability import service as availability
from services.availability.slots import SlotValidationError
from services.lawyers.profile import (
    ProfileValidationError,
    VerificationLockedError,
    update_profile,
)
from services.lawyers.verification import (
    IncompleteSubmissionError,
    VerificationConflictError,
    own_profile_for_update,
    submit,
    upload_document,
)
from services.meetings.service import meetings_by_request
from services.requests.inbox import (
    INBOX_DEFAULT_LIMIT,
    INBOX_MAX_LIMIT,
    case_ids,
    lawyer_inbox,
)
from services.requests.service import (
    CaseExistsError,
    LawyerNotVerifiedError,
    accept_request,
    decline_request,
)
from services.requests.states import InvalidRequestTransitionError, RequestStatus
from services.security.verification_storage import (
    MAX_VERIFICATION_DOC_BYTES,
    EncryptedVerificationStore,
    VerificationDocKind,
    VerificationStorageError,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.account.router import get_verification_store
from app.auth.ai_rate_limit import AI_RATE_LIMIT_MESSAGE_AR, AIRateLimiter
from app.auth.dependencies import require_lawyer
from app.auth.ownership import (
    verify_case_ownership,
    verify_conversation_ownership,
    verify_request_ownership,
)
from app.availability.schemas import (
    AvailabilityResponse,
    AvailabilitySlotResponse,
    BlockResponse,
    CreateBlockRequest,
    ReplaceSlotsRequest,
)
from app.core.config import get_settings
from app.core.timestamps import utc_clock
from app.db.models import Case, Conversation, LawyerProfile, Request, User
from app.db.session import get_db
from app.lawyer.schemas import (
    DeclineRequestBody,
    LawyerCaseResponse,
    LawyerConversationResponse,
    LawyerProfileResponse,
    LawyerRequestResponse,
    UpdateCaseNotesRequest,
    UpdateLawyerProfileRequest,
    VerificationStateResponse,
)
from app.meetings.schemas import MeetingResponse

router = APIRouter(dependencies=[Depends(require_lawyer)])


def _get_lawyer_profile(db: Session, user: User) -> LawyerProfile:
    """Helper to retrieve lawyer profile or raise 404."""
    profile = db.scalar(select(LawyerProfile).where(LawyerProfile.user_id == user.id))
    if profile is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Lawyer profile not found for authenticated user",
        )
    return profile


def _own_locked_profile(db: Session, user: User) -> LawyerProfile:
    """The same, locked: for every route that changes it or their schedule."""
    profile = own_profile_for_update(db, user.id)
    if profile is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Lawyer profile not found for authenticated user",
        )
    return profile


@router.get("/profile", response_model=LawyerProfileResponse)
def get_own_profile(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> LawyerProfileResponse:
    """The signed-in lawyer's profile (SCRUM-350)."""
    return LawyerProfileResponse.of(_get_lawyer_profile(db, current_user), current_user)


@router.patch("/profile", response_model=LawyerProfileResponse)
def update_own_profile(
    payload: UpdateLawyerProfileRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> LawyerProfileResponse:
    """Change some profile fields; returns the whole profile (SCRUM-350).

    422 for an invalid value, an unknown field (``verified`` included), or
    ``fee_min`` above ``fee_max`` after the update.
    """
    profile = _own_locked_profile(db, current_user)
    try:
        update_profile(
            db, profile, current_user, payload.model_dump(exclude_unset=True)
        )
    except ProfileValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except VerificationLockedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    db.commit()
    db.refresh(profile)
    db.refresh(current_user)
    return LawyerProfileResponse.of(profile, current_user)


# --- availability (SCRUM-378) ------------------------------------------------


BLOCK_OVERLAPS_MESSAGE_AR = "لديك موعد محجوز في هذا الوقت. ألغِ الموعد أولاً."


def _block(block) -> BlockResponse:
    return BlockResponse(
        id=block.id, start_at=block.starts_at, end_at=block.ends_at, reason=block.reason
    )


def _availability(db: Session, profile: LawyerProfile) -> AvailabilityResponse:
    return AvailabilityResponse(
        slots=[
            AvailabilitySlotResponse(
                id=s.id,
                weekday=s.weekday,
                start=s.start_time.strftime("%H:%M"),
                end=s.end_time.strftime("%H:%M"),
            )
            for s in availability.weekly_slots(db, profile.id)
        ],
        blocks=[_block(b) for b in availability.blocks(db, profile.id)],
    )


def _unprocessable(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
    )


@router.get("/availability", response_model=AvailabilityResponse)
def get_own_availability(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> AvailabilityResponse:
    """Weekly slots (local Africa/Cairo times, weekday 0 = Monday) and time off."""
    return _availability(db, _get_lawyer_profile(db, current_user))


@router.put("/availability/slots", response_model=AvailabilityResponse)
def replace_own_slots(
    payload: ReplaceSlotsRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> AvailabilityResponse:
    """Replace the whole weekly set in one transaction. 422 if any slot is
    invalid (start >= end, not on 15 minutes, overlap, more than 50); the old
    set is then left as it was."""
    profile = _own_locked_profile(db, current_user)
    try:
        slots = [s.to_slot() for s in payload.slots]
        availability.replace_slots(db, profile, slots, actor_id=current_user.id)
    except SlotValidationError as exc:
        raise _unprocessable(exc) from exc
    db.commit()
    return _availability(db, profile)


@router.post(
    "/availability/blocks",
    response_model=BlockResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_own_block(
    payload: CreateBlockRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
    now: datetime = Depends(utc_clock),
) -> BlockResponse:
    """Add time off (end after start, at most a year ahead). 409 if a booked
    meeting is in it: the lawyer cancels that first (SCRUM-381)."""
    profile = _own_locked_profile(db, current_user)
    try:
        block = availability.add_block(
            db,
            profile,
            payload.start_at,
            payload.end_at,
            payload.reason,
            actor_id=current_user.id,
            now=now,
        )
    except availability.BlockValidationError as exc:
        raise _unprocessable(exc) from exc
    except availability.BlockOverlapsMeetingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "block_overlaps_meetings",
                "message_ar": BLOCK_OVERLAPS_MESSAGE_AR,
                "retryable": False,
            },
        ) from exc
    db.commit()
    return _block(block)


@router.delete(
    "/availability/blocks/{block_id}", status_code=status.HTTP_204_NO_CONTENT
)
def delete_own_block(
    block_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> None:
    """Remove one of the lawyer's own blocks (404 unknown, 403 someone else's)."""
    profile = _own_locked_profile(db, current_user)
    try:
        availability.delete_block(db, profile, block_id, actor_id=current_user.id)
    except availability.BlockNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except availability.BlockForbiddenError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    db.commit()


@router.get("/requests", response_model=list[LawyerRequestResponse])
def list_lawyer_requests(
    request_status: RequestStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=INBOX_DEFAULT_LIMIT, ge=1, le=INBOX_MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> list[LawyerRequestResponse]:
    """The lawyer's inbox, newest first (SCRUM-358).

    ``?status=sent`` filters by status (422 if not a request status). Each
    item carries only the approved summary snapshot the client sent.
    """
    profile = _get_lawyer_profile(db, current_user)
    records = lawyer_inbox(
        db, profile.id, status=request_status, limit=limit, offset=offset
    )
    return _with_case_and_meeting(db, records)


def _with_case_and_meeting(
    db: Session, records: Sequence[Request]
) -> list[LawyerRequestResponse]:
    cases = case_ids(db, [r.id for r in records])
    meetings = {
        request_id: MeetingResponse.model_validate(m)
        for request_id, m in meetings_by_request(db, [r.id for r in records]).items()
    }
    return [
        LawyerRequestResponse.model_validate(r).model_copy(
            update={"case_id": cases.get(r.id), "meeting": meetings.get(r.id)}
        )
        for r in records
    ]


@router.get("/requests/{request_id}", response_model=LawyerRequestResponse)
def get_lawyer_request(
    request_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> LawyerRequestResponse:
    """One request assigned to this lawyer, with the approved summary snapshot.

    403 if it is another lawyer's, 404 if it doesn't exist.
    """
    req = verify_request_ownership(db, request_id, current_user)
    return _with_case_and_meeting(db, [req])[0]


def _not_sent(exc: InvalidRequestTransitionError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"This request is already {exc.current}",
    )


@router.post("/requests/{request_id}/accept", response_model=LawyerRequestResponse)
def accept_lawyer_request(
    request_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> LawyerRequestResponse:
    """Accept a request sent to this lawyer and open its case (SCRUM-347/359).

    409 unless it is sent, or if the request already has a case; 409
    ``lawyer_not_verified`` once the lawyer is no longer verified (SCRUM-550):
    they can still read their requests and decline.
    """
    req = verify_request_ownership(db, request_id, current_user)
    try:
        case = accept_request(db, req, actor_id=current_user.id)
    except LawyerNotVerifiedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "lawyer_not_verified", "message": str(exc)},
        ) from exc
    except InvalidRequestTransitionError as exc:
        raise _not_sent(exc) from exc
    except CaseExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    db.commit()
    return LawyerRequestResponse.model_validate(req).model_copy(
        update={"case_id": case.id}
    )


@router.post("/requests/{request_id}/decline", response_model=LawyerRequestResponse)
def decline_lawyer_request(
    request_id: uuid.UUID,
    payload: DeclineRequestBody | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> LawyerRequestResponse:
    """Decline a request sent to this lawyer (SCRUM-347). 409 unless it is sent.

    The optional ``reason`` is shown to the client; the client may then send
    the intake to another lawyer.
    """
    req = verify_request_ownership(db, request_id, current_user)
    reason = payload.reason if payload else None
    try:
        decline_request(db, req, reason, actor_id=current_user.id)
    except InvalidRequestTransitionError as exc:
        raise _not_sent(exc) from exc
    db.commit()
    return LawyerRequestResponse.model_validate(req)


@router.get("/cases", response_model=list[LawyerCaseResponse])
def list_lawyer_cases(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> list[LawyerCaseResponse]:
    """Retrieve all cases assigned to the authenticated lawyer."""
    profile = _get_lawyer_profile(db, current_user)
    stmt = (
        select(Case)
        .where(Case.lawyer_id == profile.id)
        .order_by(Case.created_at.desc())
    )
    records = db.scalars(stmt).all()
    return _cases_with_clients(db, records)


def _cases_with_clients(
    db: Session, records: Sequence[Case]
) -> list[LawyerCaseResponse]:
    """Cases with the client's name and email (SCRUM-360), in one query."""
    if not records:
        return []
    rows = db.execute(
        select(Request.id, User.full_name, User.email)
        .join(User, User.id == Request.client_id)
        .where(Request.id.in_([c.request_id for c in records]))
    ).all()
    contacts = {request_id: (name, email) for request_id, name, email in rows}
    responses = []
    for case_obj in records:
        name, email = contacts.get(case_obj.request_id, (None, None))
        responses.append(
            LawyerCaseResponse.model_validate(case_obj).model_copy(
                update={"client_name": name, "client_email": email}
            )
        )
    return responses


@router.get("/cases/{case_id}", response_model=LawyerCaseResponse)
def get_lawyer_case(
    case_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> LawyerCaseResponse:
    """Retrieve an assigned case for the authenticated lawyer."""
    case_obj = verify_case_ownership(db, case_id, current_user)
    return _cases_with_clients(db, [case_obj])[0]


@router.patch("/cases/{case_id}/notes", response_model=LawyerCaseResponse)
def update_case_notes(
    case_id: uuid.UUID,
    payload: UpdateCaseNotesRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> LawyerCaseResponse:
    """Update notes on an assigned case for the authenticated lawyer."""
    case_obj = verify_case_ownership(db, case_id, current_user)
    old_notes = case_obj.notes
    case_obj.notes = payload.notes
    log_event(
        db,
        actor_id=current_user.id,
        action=AuditAction.CASE_NOTES_UPDATED,
        case_id=case_obj.id,
        before={"notes": old_notes},
        after={"notes": payload.notes},
    )
    db.commit()
    db.refresh(case_obj)
    return _cases_with_clients(db, [case_obj])[0]


@router.get("/conversations", response_model=list[LawyerConversationResponse])
def list_lawyer_conversations(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> list[LawyerConversationResponse]:
    """Retrieve conversations accessible to the authenticated lawyer."""
    profile = _get_lawyer_profile(db, current_user)
    # Find conversations created by lawyer or linked to cases managed by lawyer
    stmt = (
        select(Conversation)
        .outerjoin(Case, Conversation.case_id == Case.id)
        .where(
            (Conversation.user_id == current_user.id) | (Case.lawyer_id == profile.id)
        )
        .order_by(Conversation.created_at.desc())
    )
    records = db.scalars(stmt).all()
    return [LawyerConversationResponse.model_validate(c) for c in records]


@router.get(
    "/conversations/{conversation_id}",
    response_model=LawyerConversationResponse,
)
def get_lawyer_conversation(
    conversation_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
) -> LawyerConversationResponse:
    """Retrieve a conversation accessible to the authenticated lawyer."""
    conv = verify_conversation_ownership(db, conversation_id, current_user)
    return LawyerConversationResponse.model_validate(conv)


# --- verification (SCRUM-548) ------------------------------------------------
# Lawyers upload images, see which are on file and submit; they never get the
# images back. Admins review them (app.admin.router).

UPLOAD_TYPES = frozenset({"image/jpeg", "image/png", "application/pdf"})
UPLOADS_PER_WINDOW, UPLOAD_WINDOW_SECONDS = 20, 600
INVALID_DOCUMENT_AR = (
    "تعذّر قبول الملف. ارفع صورة JPEG أو PNG أو ملف PDF واضحاً، أقل من 5 ميجابايت."
)


@lru_cache
def get_upload_rate_limiter() -> AIRateLimiter:
    return AIRateLimiter(
        max_requests=UPLOADS_PER_WINDOW, window_seconds=UPLOAD_WINDOW_SECONDS
    )


def limit_uploads(
    user: User = Depends(require_lawyer),
    limiter: AIRateLimiter = Depends(get_upload_rate_limiter),
) -> None:
    retry_after = limiter.check(f"verification:upload:{user.id}")
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message_ar": AI_RATE_LIMIT_MESSAGE_AR,
                "retryable": True,
            },
            headers={"Retry-After": str(retry_after)},
        )


def _too_large() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail={"code": "too_large", "message_ar": INVALID_DOCUMENT_AR},
    )


async def document_body(request: HTTPRequest) -> bytes:
    """The raw file, read with a cap: a body over 5 MiB is never buffered."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip()
    if content_type.lower() not in UPLOAD_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={"code": "unsupported_type", "message_ar": INVALID_DOCUMENT_AR},
        )
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_VERIFICATION_DOC_BYTES:
        raise _too_large()
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_VERIFICATION_DOC_BYTES:
            raise _too_large()
    return bytes(data)


def _locked(exc: VerificationConflictError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "verification_locked", "status": exc.status},
    )


def _state(
    profile: LawyerProfile, store: EncryptedVerificationStore
) -> VerificationStateResponse:
    days = get_settings().verification_rejected_retention_days
    return VerificationStateResponse.of(profile, store.present(profile.id), days)


@router.get("/verification", response_model=VerificationStateResponse)
def get_verification(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
    store: EncryptedVerificationStore = Depends(get_verification_store),
) -> VerificationStateResponse:
    """Where the review stands and which images are on file."""
    profile = _get_lawyer_profile(db, current_user)
    return _state(profile, store)


@router.put(
    "/verification/documents/{kind}",
    response_model=VerificationStateResponse,
    dependencies=[Depends(limit_uploads)],
)
def upload_verification_document(
    kind: VerificationDocKind,
    data: bytes = Depends(document_body),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
    store: EncryptedVerificationStore = Depends(get_verification_store),
) -> VerificationStateResponse:
    """The file is the request body, with its Content-Type (image/jpeg,
    image/png or application/pdf), at most 5 MiB. Replaces an earlier file of
    the same kind. 409 while pending or approved."""
    profile = _own_locked_profile(db, current_user)
    try:
        upload_document(profile, kind, data, store)
    except VerificationConflictError as exc:
        raise _locked(exc) from exc
    except VerificationStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "invalid_document", "message_ar": INVALID_DOCUMENT_AR},
        ) from exc
    db.commit()
    return _state(profile, store)


@router.post("/verification/submit", response_model=VerificationStateResponse)
def submit_verification(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_lawyer),
    store: EncryptedVerificationStore = Depends(get_verification_store),
) -> VerificationStateResponse:
    """Send to the admin queue. Needs all four images and full_name, niches,
    city and bar_card_number: 409 ``incomplete`` lists what's missing."""
    profile = _own_locked_profile(db, current_user)
    try:
        submit(db, profile, current_user, store)
    except VerificationConflictError as exc:
        raise _locked(exc) from exc
    except IncompleteSubmissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "incomplete", "missing": exc.missing},
        ) from exc
    db.commit()
    return _state(profile, store)
