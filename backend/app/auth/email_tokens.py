"""Single-use emailed tokens for email verification and password reset (SCRUM-562).

Rules (the ticket's done criteria):
- tokens come from ``secrets`` (256 bits) and only their SHA-256 is stored;
- each expires (verification hours, reset minutes, both configurable);
- each works once: ``used_at`` is set when it is consumed, under a row lock;
- issuing a new token deletes the user's earlier unused tokens of that purpose.

Raw tokens are returned to the caller only to build the emailed link. They are
never logged and never put in exception messages.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db.models import EmailToken, User

VERIFY_EMAIL = "verify_email"
RESET_PASSWORD = "reset_password"

TOKEN_BYTES = 32
# token_urlsafe(32) is 43 characters; anything far outside that is not ours.
MAX_TOKEN_LENGTH = 128


def utc_now() -> datetime:
    return datetime.now(UTC)


def generate_token() -> str:
    """A new random token from the OS's cryptographically secure generator."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(raw_token: str) -> str:
    """SHA-256 hex digest. The token has 256 random bits, so a fast hash is
    enough: there is nothing to brute-force."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def lock_user(db: Session, user_id: uuid.UUID) -> User | None:
    """Lock and reload the user row; None if it can't hold a session."""
    user = db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None or user.deleted_at is not None or user.role == "system":
        return None
    return user


def issue_token(
    db: Session,
    user: User,
    purpose: str,
    ttl: timedelta,
    *,
    now: datetime | None = None,
) -> str:
    """Store a new token for ``user`` and return the raw value (not committed).

    Earlier unused tokens of the same purpose stop working: a new reset link
    replaces the old one.
    """
    current = now or utc_now()
    invalidate_tokens(db, user, purpose)
    raw = generate_token()
    db.add(
        EmailToken(
            user_id=user.id,
            purpose=purpose,
            token_hash=hash_token(raw),
            created_at=current,
            expires_at=current + ttl,
        )
    )
    db.flush()
    return raw


def consume_token(
    db: Session,
    raw_token: str,
    purpose: str,
    *,
    now: datetime | None = None,
) -> User | None:
    """Mark a valid token used and return its user (not committed).

    Returns ``None`` for an unknown, wrong-purpose, expired or already used
    token, or a deleted user; callers give all of these the same answer.
    """
    if not raw_token or len(raw_token) > MAX_TOKEN_LENGTH:
        return None
    current = now or utc_now()
    wanted = (
        EmailToken.token_hash == hash_token(raw_token),
        EmailToken.purpose == purpose,
    )
    user_id = db.scalar(select(EmailToken.user_id).where(*wanted))
    # The user before the token, like the account deletion.
    user = None if user_id is None else lock_user(db, user_id)
    if user is None:
        return None
    token = db.scalar(select(EmailToken).where(*wanted).with_for_update())
    if token is None or token.used_at is not None or token.expires_at <= current:
        return None
    token.used_at = current
    db.flush()
    return user


def invalidate_tokens(db: Session, user: User, purpose: str) -> None:
    """Delete the user's unused tokens of ``purpose`` (not committed)."""
    db.execute(
        delete(EmailToken).where(
            EmailToken.user_id == user.id,
            EmailToken.purpose == purpose,
            EmailToken.used_at.is_(None),
        )
    )
