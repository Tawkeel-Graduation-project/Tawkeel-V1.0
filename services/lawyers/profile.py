"""Lawyer profile: read, partial update and admin verification (SCRUM-350).

Niches are keys from the intake's controlled list (``services.intake.niches``),
so matching a client's intake to lawyers compares the same keys. ``verified``
is changed only by an admin (``set_verified``); a lawyer can't change it.
Only verified lawyers are listed to clients and can receive new requests
(``services.requests.send``). The caller commits.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import LawyerProfile, User
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.intake.niches import SELECTABLE_NICHES
from services.lawyers.verification_states import VerificationStatus
from services.notifications.service import notify
from services.notifications.types import NotificationType, TargetType
from services.requests.service import decline_sent_requests
from services.security.verification_storage import delete_verification_document_rows

NICHE_KEYS: tuple[str, ...] = tuple(n.value for n in SELECTABLE_NICHES)
MAX_NICHES = 10
FULL_NAME_MIN, FULL_NAME_MAX = 2, 200
CITY_MAX = 200
BAR_CARD_MAX = 64  # the column is String(64)
BIO_MAX = 2000
YEARS_MAX = 70
FEE_MAX = 2_147_483_647  # the column is a PostgreSQL integer

# Editable fields; full_name lives on users, the rest on lawyer_profiles.
PROFILE_FIELDS = (
    "niches",
    "city",
    "fee_min",
    "fee_max",
    "years_experience",
    "bio",
    "bar_card_number",
)
# What the admin checked the ID against: fixed while pending or approved
# (SCRUM-548). full_name is on users, bar_card_number on lawyer_profiles.
LOCKED_WHILE_REVIEWED = ("full_name", "bar_card_number")
LOCKED_STATUSES = (VerificationStatus.PENDING, VerificationStatus.APPROVED)

ADMIN_LIST_DEFAULT_LIMIT = 50
ADMIN_LIST_MAX_LIMIT = 100


class ProfileValidationError(ValueError):
    """The update breaks a rule that spans fields (HTTP 422)."""


class ProfileNotFoundError(LookupError):
    """No lawyer profile with this id (HTTP 404)."""


class IncompleteProfileError(ValueError):
    """The profile lacks what a client needs to choose the lawyer (HTTP 409)."""


class SelfReviewError(PermissionError):
    """An admin may not decide on their own lawyer profile (HTTP 403)."""


class VerificationLockedError(ValueError):
    """The name or bar card number can't change while under review or approved
    (HTTP 409)."""


def get_profile(db: Session, user_id: uuid.UUID) -> LawyerProfile | None:
    return db.scalar(select(LawyerProfile).where(LawyerProfile.user_id == user_id))


def ensure_unlocked(
    profile: LawyerProfile, user: User, changes: dict[str, Any]
) -> None:
    """VerificationLockedError if ``changes`` alter the name or bar card number
    while the verification is pending or approved. Shared by PATCH
    /lawyer/profile and PATCH /me/account (SCRUM-565)."""
    current = {"full_name": user.full_name, "bar_card_number": profile.bar_card_number}
    locked = [
        f for f in LOCKED_WHILE_REVIEWED if f in changes and changes[f] != current[f]
    ]
    if profile.verification_status in LOCKED_STATUSES and locked:
        raise VerificationLockedError(
            f"{', '.join(locked)} can't change while the verification is pending"
            " or approved"
        )


def update_profile(
    db: Session, profile: LawyerProfile, user: User, changes: dict[str, Any]
) -> list[str]:
    """Apply already validated ``changes``; return the names of changed fields.

    Logs ``profile.updated`` with the field names only, never values (like
    ``summary.edited``). Nothing is logged when nothing changed.
    """
    fee_min = changes.get("fee_min", profile.fee_min)
    fee_max = changes.get("fee_max", profile.fee_max)
    if fee_min is not None and fee_max is not None and fee_min > fee_max:
        raise ProfileValidationError("fee_min must not be greater than fee_max")

    ensure_unlocked(profile, user, changes)

    changed = []
    if "full_name" in changes and changes["full_name"] != user.full_name:
        user.full_name = changes["full_name"]
        changed.append("full_name")
    for field in PROFILE_FIELDS:
        if field in changes and changes[field] != getattr(profile, field):
            setattr(profile, field, changes[field])
            changed.append(field)
    if changed:
        log_event(
            db,
            actor_id=user.id,
            action=AuditAction.PROFILE_UPDATED,
            after={"changed_fields": sorted(changed)},
        )
    return sorted(changed)


def list_profiles(
    db: Session,
    *,
    verified: bool | None = None,
    limit: int = ADMIN_LIST_DEFAULT_LIMIT,
    offset: int = 0,
) -> list[tuple[LawyerProfile, User]]:
    """Lawyer profiles with their users, newest registration first."""
    stmt = select(LawyerProfile, User).join(User, LawyerProfile.user_id == User.id)
    if verified is not None:
        stmt = stmt.where(LawyerProfile.verified.is_(verified))
    stmt = (
        stmt.order_by(User.created_at.desc(), LawyerProfile.id)
        .limit(limit)
        .offset(offset)
    )
    return [(profile, user) for profile, user in db.execute(stmt).all()]


def missing_for_verification(profile: LawyerProfile, user: User) -> list[str]:
    """Fields a client needs before the lawyer may be listed."""
    missing = []
    if not (user.full_name or "").strip():
        missing.append("full_name")
    if not profile.niches:
        missing.append("niches")
    if not (profile.city or "").strip():
        missing.append("city")
    return missing


def set_verified(
    db: Session, profile_id: uuid.UUID, verified: bool, *, actor_id: uuid.UUID
) -> tuple[LawyerProfile, User]:
    """Verify or unverify a lawyer; a no-op (no audit) if already so.

    Unverifying hides the lawyer from clients and blocks new requests; the
    requests still ``sent`` to them are declined in the same transaction
    (SCRUM-550), so their clients can send elsewhere. Accepted requests and
    cases are not touched. The review status follows
    (SCRUM-548): verified -> approved; unverified -> not_submitted, because the
    images were deleted at approval and an unverify has no reason to show.
    Raises SelfReviewError if ``actor_id`` owns the profile.
    """
    row = db.execute(
        select(LawyerProfile, User)
        .join(User, LawyerProfile.user_id == User.id)
        .where(LawyerProfile.id == profile_id)
        .with_for_update(of=LawyerProfile)
    ).first()
    if row is None:
        raise ProfileNotFoundError("Lawyer profile not found")
    profile, user = row
    if user.id == actor_id:
        raise SelfReviewError("An admin can't decide on their own profile")
    if profile.verified == verified:
        return profile, user
    if verified:
        missing = missing_for_verification(profile, user)
        if missing:
            raise IncompleteProfileError(
                "Profile is incomplete; missing: " + ", ".join(missing)
            )
    now = datetime.now(UTC)
    profile.verified = verified
    profile.verified_at = now.replace(tzinfo=None)
    profile.verified_by = actor_id
    profile.verification_status = (
        VerificationStatus.APPROVED if verified else VerificationStatus.NOT_SUBMITTED
    ).value
    profile.decided_at = now
    profile.rejection_reason_code = profile.rejection_note = None
    if not verified:
        profile.submitted_at = None
        decline_sent_requests(db, profile.id, actor_id=actor_id)
    # The image files are removed by the caller after its commit (SCRUM-556).
    delete_verification_document_rows(db, user.id)
    log_event(
        db,
        actor_id=actor_id,
        action=AuditAction.LAWYER_VERIFIED
        if verified
        else AuditAction.LAWYER_UNVERIFIED,
        # Which profile, never its contents.
        after={"lawyer_profile_id": str(profile.id)},
    )
    if verified:  # SCRUM-571: queue approve and /verify both come here
        notify(
            db,
            user.id,
            NotificationType.VERIFICATION_APPROVED,
            TargetType.VERIFICATION,
            profile.id,
        )
    return profile, user
