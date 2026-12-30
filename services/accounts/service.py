"""Account settings (SCRUM-565): the signed-in user's name and phone, and
their password. The caller validates input and commits."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.auth.refresh_tokens import revoke_all
from app.auth.security import hash_password
from app.db.models import User
from services.accounts.live import lock_live_user
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.lawyers.profile import ensure_unlocked
from services.lawyers.verification import own_profile_for_update

ACCOUNT_FIELDS = ("full_name", "phone")


def update_account(db: Session, user: User, changes: dict[str, Any]) -> list[str]:
    """Apply validated ``changes``; return the names of the changed fields.

    A lawyer's name lives on ``users.full_name`` (the one their profile shows)
    and follows the verification lock: VerificationLockedError while pending
    or approved. The profile is locked so a submission can't interleave.
    AccountDeletedError if the user deleted their data meanwhile.
    """
    if "full_name" in changes and user.role == "lawyer":
        profile = own_profile_for_update(db, user.id)
        if profile is not None:
            ensure_unlocked(profile, user, {"full_name": changes["full_name"]})
    lock_live_user(db, user.id)
    changed = [
        f for f in ACCOUNT_FIELDS if f in changes and changes[f] != getattr(user, f)
    ]
    for field in changed:
        setattr(user, field, changes[field])
    if changed:
        log_event(
            db,
            actor_id=user.id,
            action=AuditAction.ACCOUNT_UPDATED,
            after={"changed_fields": changed},
        )
    return changed


def set_password(
    db: Session,
    user: User,
    new_password: str,
    *,
    action: AuditAction = AuditAction.ACCOUNT_PASSWORD_CHANGED,
) -> None:
    """Store the new password and end every token issued before now: access
    tokens (see app.auth.security.password_stamp) and refresh tokens.
    ``action`` is the audit entry: changed while signed in, or reset with an
    emailed link (SCRUM-562)."""
    user.password_hash = hash_password(new_password)
    user.password_changed_at = datetime.now(UTC)
    # The flush locks the user row, so a refresh or login running at the same
    # time has either committed its token (revoked here) or will see the change.
    db.flush()
    revoke_all(db, user.id)
    log_event(db, actor_id=user.id, action=action)
    db.flush()
