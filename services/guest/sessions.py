"""Guest session tokens, lookup, activity and notice acceptance (SCRUM-538).

The guest credential is an opaque bearer token: ``gst_`` + 32 random bytes
from ``secrets``. Only its SHA-256 is stored. It is not a JWT, so the user
authentication (``get_current_user``) can never decode it, and a user JWT never
matches a stored guest hash.

A session is valid until whichever comes first: ``expires_at`` (absolute
lifetime) or ``GUEST_SESSION_IDLE_MINUTES`` since ``last_active_at``.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.models import GuestSession
from services.legal.registry import CURRENT, GUEST_NOTICE, check_current

TOKEN_PREFIX = "gst_"
TOKEN_BYTES = 32
MAX_TOKEN_LENGTH = 128
# last_active_at is written at most this often per session, so a burst of
# requests is not a burst of writes. SCRUM-541's idle limit is in minutes.
ACTIVITY_WRITE_INTERVAL = timedelta(seconds=60)


def utc_now() -> datetime:
    return datetime.now(UTC)


def generate_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)


def hash_value(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def create_session(
    db: Session,
    *,
    device_id: str,
    ttl: timedelta,
    now: datetime | None = None,
) -> tuple[GuestSession, str]:
    """Store a new session and return it with the raw token (not committed)."""
    current = now or utc_now()
    raw = generate_token()
    session = GuestSession(
        token_hash=hash_value(raw),
        device_hash=hash_value(device_id),
        created_at=current,
        last_active_at=current,
        expires_at=current + ttl,
    )
    db.add(session)
    db.flush()
    return session, raw


def is_active(
    session: GuestSession, *, idle: timedelta, now: datetime | None = None
) -> bool:
    current = now or utc_now()
    return session.expires_at > current and session.last_active_at + idle > current


def find_active_session(
    db: Session,
    raw_token: str,
    *,
    idle: timedelta,
    now: datetime | None = None,
) -> GuestSession | None:
    """The session for a bearer token, or None if unknown, expired or idle."""
    if not raw_token.startswith(TOKEN_PREFIX) or len(raw_token) > MAX_TOKEN_LENGTH:
        return None
    session = db.scalar(
        select(GuestSession).where(GuestSession.token_hash == hash_value(raw_token))
    )
    if session is None or not is_active(session, idle=idle, now=now):
        return None
    return session


def touch(db: Session, session: GuestSession, *, now: datetime | None = None) -> bool:
    """Record activity, at most once per ``ACTIVITY_WRITE_INTERVAL``.

    Returns True when it wrote (and committed). The UPDATE is conditional, so
    concurrent requests of one session write once.
    """
    current = now or utc_now()
    if current - session.last_active_at < ACTIVITY_WRITE_INTERVAL:
        return False
    result = db.execute(
        update(GuestSession)
        .where(
            GuestSession.id == session.id,
            GuestSession.last_active_at < current - ACTIVITY_WRITE_INTERVAL,
        )
        .values(last_active_at=current)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    session.last_active_at = current
    return bool(result.rowcount)


def notice_accepted(session: GuestSession) -> bool:
    """True when this session accepted the current guest notice."""
    return session.notice_version == CURRENT[GUEST_NOTICE]


def accept_notice(
    db: Session, session: GuestSession, version: str, *, now: datetime | None = None
) -> GuestSession:
    """Record acceptance of the current notice (StaleVersionError if older)."""
    text = check_current(GUEST_NOTICE, version)
    session.notice_version = text.version
    session.notice_sha256 = text.sha256
    session.notice_accepted_at = now or utc_now()
    db.commit()
    return session
