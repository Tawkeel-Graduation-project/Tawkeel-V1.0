"""Guest authentication for the ``/guest`` routes (SCRUM-538).

Guests send ``Authorization: Bearer gst_...``. Only these dependencies read
that token; every user route uses ``get_current_user``, which decodes JWTs and
therefore never accepts a guest token (and a user JWT is never a guest token).

Order for a guest question: ``get_guest_session`` (401) ->
``enforce_guest_ai_rate_limit`` (429) -> ``require_guest_notice`` (403) ->
``app.guest.quota.get_guest_question_charge`` (402, SCRUM-542).
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from services.guest.sessions import find_active_session, notice_accepted, touch
from services.legal.registry import CURRENT, GUEST_NOTICE
from sqlalchemy.orm import Session

from app.auth.dependencies import bearer_scheme
from app.auth.guest_abuse import (
    GUEST_RATE_LIMIT_MESSAGE_AR,
    GuestAbuseLimiter,
    get_guest_abuse_limiter,
)
from app.core.config import Settings, get_settings
from app.db.models import GuestSession
from app.db.session import get_db

GUEST_SESSION_INVALID = {
    "code": "guest_session_invalid",
    "message_ar": "انتهت جلسة الزائر. ابدأ جلسة جديدة لمتابعة الأسئلة.",
}
NOTICE_REQUIRED = "notice_required"


def guest_session_invalid() -> HTTPException:
    """The one 401 for any guest token that can't be used."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=GUEST_SESSION_INVALID,
        headers={"WWW-Authenticate": "Bearer"},
    )


def guest_session_busy() -> HTTPException:
    """503: the session is locked by another request. Not a 401, which would
    tell the frontend to throw away a session that may still be good."""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "guest_session_busy",
            "message_ar": "تعذّر حفظ سؤالك الآن. حاول مرة أخرى بعد لحظات.",
            "retryable": True,
        },
        headers={"Retry-After": "1"},
    )


def get_guest_session(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> GuestSession:
    """The caller's active guest session, or one 401 for a missing, unknown,
    tampered, expired, idle or claimed token (the answer never says which)."""
    session = None
    if credentials is not None and credentials.credentials:
        session = find_active_session(
            db,
            credentials.credentials,
            idle=timedelta(minutes=settings.guest_session_idle_minutes),
        )
    if session is None:
        raise guest_session_invalid()
    touch(db, session)
    return session


def enforce_guest_ai_rate_limit(
    request: Request,
    session: GuestSession = Depends(get_guest_session),
    limiter: GuestAbuseLimiter = Depends(get_guest_abuse_limiter),
) -> GuestSession:
    """SCRUM-491's per-IP and per-device limits for guest AI calls."""
    ip = request.client.host if request.client else "unknown"
    retry_after = limiter.check_ai_call(ip=ip, device_id=session.device_hash)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message_ar": GUEST_RATE_LIMIT_MESSAGE_AR,
                "retryable": True,
            },
            headers={"Retry-After": str(retry_after)},
        )
    return session


def require_guest_notice(
    session: GuestSession = Depends(enforce_guest_ai_rate_limit),
) -> GuestSession:
    """403 ``notice_required`` until this session accepted the current guest
    notice (``POST /guest/notice``)."""
    if not notice_accepted(session):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": NOTICE_REQUIRED,
                "message_ar": "يرجى قراءة إشعار الاستخدام والموافقة عليه قبل السؤال.",
                "version": CURRENT[GUEST_NOTICE],
            },
        )
    return session
