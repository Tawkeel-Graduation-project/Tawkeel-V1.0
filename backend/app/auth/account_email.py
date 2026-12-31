"""Email verification and password reset flows (SCRUM-562).

Routers call these functions; emails are handed to FastAPI background tasks so
the HTTP response never waits for (or reveals anything through) the provider.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from urllib.parse import quote

from fastapi import BackgroundTasks
from services.accounts.service import set_password
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.email import EmailDeliveryError, EmailSender, build_email_sender
from services.email.templates import password_reset_email, verification_email
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.ai_rate_limit import AIRateLimiter
from app.auth.email_tokens import (
    RESET_PASSWORD,
    VERIFY_EMAIL,
    consume_token,
    invalidate_tokens,
    issue_token,
    lock_user,
    utc_now,
)
from app.core.config import Settings, get_settings
from app.db.models import User

logger = logging.getLogger(__name__)

# Roles that can receive account emails ("system" is the audit actor).
EMAIL_ROLES = ("client", "lawyer", "admin")


@lru_cache(maxsize=1)
def get_email_sender() -> EmailSender:
    """FastAPI dependency: the configured sender (tests override it)."""
    return build_email_sender(get_settings())


@dataclass
class EmailRateLimiter:
    """Per-email and per-IP sliding windows for the emailed-link endpoints.

    In memory and per process, like the login limiter: limits reset on restart
    and are not shared between workers.
    """

    per_email: AIRateLimiter
    per_ip: AIRateLimiter

    def check(self, *, email: str, ip: str) -> int | None:
        """Count one request that sends an email; return Retry-After seconds
        when over a limit.

        The IP comes first, and a request it blocks never counts against the
        email: otherwise one blocked client could use up someone else's
        allowance and stop them from getting their reset link.
        """
        ip_wait = self.per_ip.check(f"email-ip:{ip}")
        if ip_wait is not None:
            return ip_wait
        return self.per_email.check(f"email:{email}")

    def check_token_attempt(self, *, ip: str) -> int | None:
        """Count one verify-email or reset-password request. Same per-IP limit
        in its own window, so asking for links never blocks using one."""
        return self.per_ip.check(f"email-token-ip:{ip}")


@lru_cache(maxsize=1)
def get_email_rate_limiter() -> EmailRateLimiter:
    settings = get_settings()
    window = settings.email_rate_limit_window_seconds
    return EmailRateLimiter(
        per_email=AIRateLimiter(
            max_requests=settings.email_rate_limit_per_email, window_seconds=window
        ),
        per_ip=AIRateLimiter(
            max_requests=settings.email_rate_limit_per_ip, window_seconds=window
        ),
    )


def _deliver(sender: EmailSender, message, kind: str) -> None:
    """Background task. Failures are logged without the body, link or token."""
    try:
        sender.send(message)
    except EmailDeliveryError as exc:
        logger.warning("Email delivery failed (%s): %s", kind, exc)
    except Exception as exc:  # never let a provider bug surface the token
        logger.warning(
            "Email delivery failed (%s): unexpected %s", kind, type(exc).__name__
        )


def _link(settings: Settings, path: str, raw_token: str) -> str:
    return f"{settings.frontend_url}{path}?token={quote(raw_token, safe='')}"


def _find_user(db: Session, email: str) -> User | None:
    user_id = db.scalar(select(User.id).where(User.email == email))
    # Locked before their tokens, like the account deletion.
    user = None if user_id is None else lock_user(db, user_id)
    if user is None or user.role not in EMAIL_ROLES:
        return None
    return user


def send_verification(
    db: Session,
    user: User,
    background: BackgroundTasks,
    sender: EmailSender,
    settings: Settings,
) -> None:
    """Issue a verification token, commit, and queue the email."""
    ttl_hours = settings.email_verification_token_ttl_hours
    raw = issue_token(db, user, VERIFY_EMAIL, timedelta(hours=ttl_hours))
    db.commit()
    message = verification_email(
        to=user.email,
        full_name=user.full_name,
        link=_link(settings, "/verify-email", raw),
        ttl_hours=ttl_hours,
    )
    background.add_task(_deliver, sender, message, "verify_email")


def request_verification_resend(
    db: Session,
    email: str,
    background: BackgroundTasks,
    sender: EmailSender,
    settings: Settings,
) -> None:
    """Send a new link only to an existing, still unverified account. The
    caller answers the same either way."""
    user = _find_user(db, email)
    if user is None or user.email_verified_at is not None:
        return
    send_verification(db, user, background, sender, settings)


def request_password_reset(
    db: Session,
    email: str,
    background: BackgroundTasks,
    sender: EmailSender,
    settings: Settings,
) -> None:
    """Email a reset link if the account exists. Earlier unused reset links
    stop working. The caller answers the same either way."""
    user = _find_user(db, email)
    if user is None:
        return
    ttl_minutes = settings.password_reset_token_ttl_minutes
    raw = issue_token(db, user, RESET_PASSWORD, timedelta(minutes=ttl_minutes))
    db.commit()
    message = password_reset_email(
        to=user.email,
        full_name=user.full_name,
        link=_link(settings, "/reset-password", raw),
        ttl_minutes=ttl_minutes,
    )
    background.add_task(_deliver, sender, message, "reset_password")


def verify_email(db: Session, raw_token: str) -> User | None:
    """Consume a verification token and mark the user verified."""
    user = consume_token(db, raw_token, VERIFY_EMAIL)
    if user is None:
        db.rollback()
        return None
    if user.email_verified_at is None:
        user.email_verified_at = utc_now()
    invalidate_tokens(db, user, VERIFY_EMAIL)
    log_event(db, actor_id=user.id, action=AuditAction.ACCOUNT_EMAIL_VERIFIED)
    db.commit()
    return user


def reset_password(db: Session, raw_token: str, new_password: str) -> User | None:
    """Consume a reset token, set the new password and sign out everywhere."""
    user = consume_token(db, raw_token, RESET_PASSWORD)
    if user is None:
        db.rollback()
        return None
    # Ends every token issued before now, as POST /me/password does.
    set_password(db, user, new_password, action=AuditAction.ACCOUNT_PASSWORD_RESET)
    # Opening a link sent to the address proves the user owns it.
    if user.email_verified_at is None:
        user.email_verified_at = utc_now()
    invalidate_tokens(db, user, RESET_PASSWORD)
    db.commit()
    return user
