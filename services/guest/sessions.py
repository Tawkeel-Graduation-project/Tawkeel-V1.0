"""Guest session tokens, lookup, activity and notice acceptance (SCRUM-538).

The guest credential is an opaque bearer token: ``gst_`` + 32 random bytes
from ``secrets``. Only its SHA-256 is stored. It is not a JWT, so the user
authentication (``get_current_user``) can never decode it, and a user JWT never
matches a stored guest hash.

A session is valid until whichever comes first: ``expires_at`` (absolute
lifetime) or ``GUEST_SESSION_IDLE_MINUTES`` since ``last_active_at``.

Every time here is the database's ``now()``, written and compared in SQL, like
the cleanup job's (SCRUM-541): the API and the job run in different containers,
and a difference between their clocks must not end a session early.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import timedelta

from sqlalchemy import and_, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from app.db.models import GuestSession
from services.legal.registry import CURRENT, GUEST_NOTICE, check_current

TOKEN_PREFIX = "gst_"
TOKEN_BYTES = 32
MAX_TOKEN_LENGTH = 128
# last_active_at is written at most this often per session, so a burst of
# requests is not a burst of writes. SCRUM-541's idle limit is in minutes.
ACTIVITY_WRITE_INTERVAL = timedelta(seconds=60)
LOCK_NOT_AVAILABLE = "55P03"  # PostgreSQL's SQLSTATE for a lock_timeout


class GuestSessionEndedError(Exception):
    """The guest session was claimed or deleted after the request's check."""


class GuestSessionBusyError(Exception):
    """Another transaction kept the guest session locked for too long."""


def generate_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)


def is_token(value: str) -> bool:
    """True if ``value`` has the shape of a guest token."""
    return value.startswith(TOKEN_PREFIX) and len(value) <= MAX_TOKEN_LENGTH


def hash_value(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def create_session(
    db: Session,
    *,
    device_id: str,
    ttl: timedelta,
) -> tuple[GuestSession, str]:
    """Store a new session and return it with the raw token (not committed)."""
    raw = generate_token()
    session = GuestSession(
        token_hash=hash_value(raw),
        device_hash=hash_value(device_id),
        created_at=func.now(),
        last_active_at=func.now(),
        expires_at=func.now() + ttl,
    )
    db.add(session)
    db.flush()
    return session, raw


def is_active(idle: timedelta):
    """SQL condition: neither expired nor idle, by the database's clock."""
    return and_(
        GuestSession.expires_at > func.now(),
        GuestSession.last_active_at > func.now() - idle,
    )


def find_active_session(
    db: Session,
    raw_token: str,
    *,
    idle: timedelta,
) -> GuestSession | None:
    """The session for a bearer token, or None if unknown, expired, idle or
    already claimed by an account (SCRUM-544)."""
    if not is_token(raw_token):
        return None
    return db.scalar(
        select(GuestSession).where(
            GuestSession.token_hash == hash_value(raw_token),
            is_active(idle),
            GuestSession.claimed_at.is_(None),
        )
    )


def lock_open_session(db: Session, session_id: uuid.UUID) -> None:
    """Lock the session until the caller commits, before it adds a conversation.

    Waits for a claim (SCRUM-544) or a deletion in progress; raises
    GuestSessionEndedError if one of them finished first. Without this, a chat
    created right after the claim would belong to a session nobody can use.
    Same lock order as both: guest session, then conversations.

    Waits at most 3 seconds, then raises GuestSessionBusyError. After either
    error the caller must roll back: a refused row can still be locked. Call it
    from a worker thread, never on the event loop.
    """
    db.execute(text("SET LOCAL lock_timeout = '3s'"))
    try:
        found = db.scalar(
            select(GuestSession.id)
            .where(GuestSession.id == session_id, GuestSession.claimed_at.is_(None))
            .with_for_update()
        )
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) != LOCK_NOT_AVAILABLE:
            raise
        raise GuestSessionBusyError from exc
    if found is None:
        raise GuestSessionEndedError


def touch(db: Session, session: GuestSession) -> bool:
    """Record activity, at most once per ``ACTIVITY_WRITE_INTERVAL``.

    Returns True when it wrote (and committed). The UPDATE is conditional, so
    concurrent requests of one session write once.
    """
    written = db.scalar(
        update(GuestSession)
        .where(
            GuestSession.id == session.id,
            GuestSession.last_active_at < func.now() - ACTIVITY_WRITE_INTERVAL,
        )
        .values(last_active_at=func.now())
        .returning(GuestSession.last_active_at)
        .execution_options(synchronize_session=False)
    )
    if written is None:
        return False
    db.commit()
    # Already stored: not a pending change for a later flush to write again.
    set_committed_value(session, "last_active_at", written)
    return True


def notice_accepted(session: GuestSession) -> bool:
    """True when this session accepted the current guest notice."""
    return session.notice_version == CURRENT[GUEST_NOTICE]


def accept_notice(db: Session, session: GuestSession, version: str) -> GuestSession:
    """Record acceptance of the current notice (StaleVersionError if older)."""
    notice = check_current(GUEST_NOTICE, version)
    session.notice_version = notice.version
    session.notice_sha256 = notice.sha256
    session.notice_accepted_at = func.now()
    db.commit()
    return session
