"""Refresh tokens with rotation and reuse detection (SCRUM-567).

A login starts a *family*. Each refresh marks the presented token used and
adds its replacement to the family, so a family has one usable token at a
time. Only SHA-256 hashes are stored; raw tokens are returned to the caller
for the response and never logged.

- A used token presented again means two parties hold it: the whole family is
  revoked. The exception is a short grace period while the replacement is still
  unused (two tabs refreshing at once, or a lost response): the caller still
  gets nothing, but the family survives.
- Each token expires after REFRESH_TOKEN_EXPIRE_DAYS, and never later than
  REFRESH_TOKEN_MAX_FAMILY_DAYS after the login.

Lock order everywhere: the user row, then its refresh tokens (account deletion
does the same). Without the user lock, a refresh or login running next to a
password change or logout could add a token that the revocation never sees.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache

from services.audit.actions import AuditAction
from services.audit.service import log_event
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.auth.ai_rate_limit import AIRateLimiter
from app.auth.email_tokens import (
    MAX_TOKEN_LENGTH,
    generate_token,
    hash_token,
    utc_now,
)
from app.auth.security import password_stamp
from app.core.config import Settings, get_settings
from app.db.models import RefreshToken, User


@dataclass(frozen=True)
class IssuedRefreshToken:
    user: User
    family_id: uuid.UUID
    raw_token: str = field(repr=False)
    expires_in: int  # seconds


@lru_cache(maxsize=1)
def get_refresh_rate_limiter() -> AIRateLimiter:
    """Per-IP sliding window for /auth/refresh, in memory and per process."""
    settings = get_settings()
    return AIRateLimiter(
        max_requests=settings.refresh_rate_limit_per_ip,
        window_seconds=settings.refresh_rate_limit_window_seconds,
    )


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


def _add_token(
    db: Session,
    user: User,
    settings: Settings,
    *,
    family_id: uuid.UUID,
    family_started_at: datetime,
    now: datetime,
) -> tuple[RefreshToken, IssuedRefreshToken]:
    raw = generate_token()
    expires_at = min(
        now + timedelta(days=settings.refresh_token_expire_days),
        family_started_at + timedelta(days=settings.refresh_token_max_family_days),
    )
    token = RefreshToken(
        user_id=user.id,
        family_id=family_id,
        token_hash=hash_token(raw),
        created_at=now,
        family_started_at=family_started_at,
        expires_at=expires_at,
    )
    db.add(token)
    db.flush()
    return token, IssuedRefreshToken(
        user=user,
        family_id=family_id,
        raw_token=raw,
        expires_in=int((expires_at - now).total_seconds()),
    )


def start_family(
    db: Session, user: User, settings: Settings, *, now: datetime | None = None
) -> IssuedRefreshToken | None:
    """First refresh token of a new session (not committed).

    ``user`` was authenticated without a lock. Returns None if the account was
    deleted or its password changed since then: the caller must refuse the
    login. Also deletes the user's expired tokens, which keeps the table small.
    """
    authenticated_stamp = password_stamp(user.password_changed_at)
    locked = lock_user(db, user.id)
    if locked is None or password_stamp(locked.password_changed_at) != (
        authenticated_stamp
    ):
        return None
    current = now or utc_now()
    db.execute(
        delete(RefreshToken).where(
            RefreshToken.user_id == locked.id, RefreshToken.expires_at <= current
        )
    )
    _token, issued = _add_token(
        db,
        locked,
        settings,
        family_id=uuid.uuid4(),
        family_started_at=current,
        now=current,
    )
    return issued


def rotate(
    db: Session, raw_token: str, settings: Settings, *, now: datetime | None = None
) -> IssuedRefreshToken | None:
    """Exchange a refresh token for its replacement, and commit.

    Returns None for an unknown, expired, used or revoked token and for a
    deleted user; callers give all of these the same answer. Revoking a family
    after reuse is committed here, so the caller's 401 can't roll it back.
    """
    issued = _rotate(db, raw_token, settings, now)
    db.commit()  # also releases the locks when nothing changed
    return issued


def _rotate(
    db: Session, raw_token: str, settings: Settings, now: datetime | None
) -> IssuedRefreshToken | None:
    if not raw_token or len(raw_token) > MAX_TOKEN_LENGTH:
        return None
    found = db.execute(
        select(RefreshToken.id, RefreshToken.user_id).where(
            RefreshToken.token_hash == hash_token(raw_token)
        )
    ).first()
    if found is None:
        return None
    user = lock_user(db, found.user_id)
    if user is None:
        return None
    # Read again under the lock: a concurrent refresh may just have used it.
    token = db.scalar(
        select(RefreshToken)
        .where(RefreshToken.id == found.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    current = now or utc_now()  # after waiting for the locks
    max_age = timedelta(days=settings.refresh_token_max_family_days)
    if (
        token is None
        or token.revoked_at is not None
        or token.expires_at <= current
        or token.family_started_at + max_age <= current
    ):
        return None
    if token.used_at is not None:
        if not _within_grace(db, token, settings, current):
            revoke_family(db, user.id, token.family_id, now=current)
            log_event(
                db,
                actor_id=user.id,
                action=AuditAction.AUTH_REFRESH_TOKEN_REUSED,
                after={"family_id": str(token.family_id), "token_id": str(token.id)},
            )
        return None

    replacement, issued = _add_token(
        db,
        user,
        settings,
        family_id=token.family_id,
        family_started_at=token.family_started_at,
        now=current,
    )
    token.used_at = current
    token.replaced_by_id = replacement.id
    db.flush()
    return issued


def _within_grace(
    db: Session, token: RefreshToken, settings: Settings, now: datetime
) -> bool:
    """Used only moments ago, and its replacement has not been used yet."""
    grace = timedelta(seconds=settings.refresh_reuse_grace_seconds)
    if now - token.used_at >= grace or token.replaced_by_id is None:
        return False
    replacement_unused = db.scalar(
        select(RefreshToken.id).where(
            RefreshToken.id == token.replaced_by_id, RefreshToken.used_at.is_(None)
        )
    )
    return replacement_unused is not None


def revoke_family(
    db: Session,
    user_id: uuid.UUID,
    family_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> None:
    """End one session (not committed). Lock the user row first."""
    db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.user_id == user_id,
            RefreshToken.family_id == family_id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=now or utc_now())
    )


def revoke_all(db: Session, user_id: uuid.UUID, *, now: datetime | None = None) -> None:
    """End every session of the user (not committed). Lock the user row first."""
    db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now or utc_now())
    )
