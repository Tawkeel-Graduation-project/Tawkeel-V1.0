"""Lawyer verification review: upload, submit, approve, reject (SCRUM-548).

not_submitted / rejected --upload, submit--> pending --approve--> approved
                                             pending --reject---> rejected

Images live encrypted on disk (``EncryptedVerificationStore``); the lawyer can
upload and replace them only while not_submitted or rejected, and can never
read them back. Approval goes through ``set_verified`` (so ``verified`` and
the review status stay in step, and the images are purged as before). Reject
keeps the images for VERIFICATION_REJECTED_RETENTION_DAYS so the lawyer can
replace just the bad one; ``services.lawyers.verification_purge`` deletes them
after that (SCRUM-556). The caller commits, and removes image files only after
its commit. Audit events carry ids, kinds and reason codes only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import LawyerProfile, User
from services.accounts.live import lock_live_user
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.lawyers.profile import (
    ProfileNotFoundError,
    SelfReviewError,
    missing_for_verification,
    set_verified,
)
from services.lawyers.verification_states import (
    REJECTION_NOTE_MAX,
    RejectionReason,
    VerificationStatus,
)
from services.notifications.service import notify
from services.notifications.types import NotificationType, TargetType
from services.security.verification_storage import (
    EncryptedVerificationStore,
    VerificationDocKind,
)

S = VerificationStatus
EDITABLE = (S.NOT_SUBMITTED, S.REJECTED)


class VerificationConflictError(ValueError):
    """The action doesn't fit the current status (HTTP 409)."""

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


class IncompleteSubmissionError(ValueError):
    """Documents or profile fields are missing (HTTP 409)."""

    def __init__(self, missing: list[str]) -> None:
        super().__init__("missing: " + ", ".join(missing))
        self.missing = missing


def documents_expire_at(profile: LawyerProfile, retention_days: int) -> datetime | None:
    """When a rejected lawyer's images will be purged; None in other states."""
    if profile.verification_status != S.REJECTED or profile.decided_at is None:
        return None
    return profile.decided_at + timedelta(days=retention_days)


def own_profile_for_update(db: Session, user_id: uuid.UUID) -> LawyerProfile | None:
    """The lawyer's profile, locked for whatever they save about themselves, so
    neither an admin decision nor a deletion of their data can interleave.
    AccountDeletedError if they deleted it meanwhile."""
    # The profile first: the lock order in services.requests.service.
    profile = db.scalar(
        select(LawyerProfile).where(LawyerProfile.user_id == user_id).with_for_update()
    )
    lock_live_user(db, user_id)
    return profile


def _for_review(
    db: Session, profile_id: uuid.UUID, admin_id: uuid.UUID
) -> tuple[LawyerProfile, User]:
    row = db.execute(
        select(LawyerProfile, User)
        .join(User, LawyerProfile.user_id == User.id)
        .where(LawyerProfile.id == profile_id)
        .with_for_update(of=LawyerProfile)
    ).first()
    if row is None:
        raise ProfileNotFoundError("Lawyer profile not found")
    profile, user = row
    if user.id == admin_id:
        raise SelfReviewError("An admin can't decide on their own profile")
    if profile.verification_status != S.PENDING:
        raise VerificationConflictError(
            profile.verification_status, "Only a pending verification can be decided"
        )
    return profile, user


def _require_editable(profile: LawyerProfile) -> None:
    if profile.verification_status not in EDITABLE:
        raise VerificationConflictError(
            profile.verification_status,
            "Documents can't change while the verification is pending or approved",
        )


def upload_document(
    profile: LawyerProfile,
    kind: VerificationDocKind,
    data: bytes,
    store: EncryptedVerificationStore,
) -> None:
    """Store (or replace) one image. VerificationStorageError if the file is
    refused (empty, over 5 MiB, not JPEG/PNG/PDF, or flagged as malware)."""
    _require_editable(profile)
    store.save(profile.id, kind, data)


def missing_for_submission(
    profile: LawyerProfile, user: User, store: EncryptedVerificationStore
) -> list[str]:
    missing = [kind for kind, ok in store.present(profile.id).items() if not ok]
    missing += missing_for_verification(profile, user)
    if not (profile.bar_card_number or "").strip():
        missing.append("bar_card_number")
    return missing


def submit(
    db: Session, profile: LawyerProfile, user: User, store: EncryptedVerificationStore
) -> None:
    """Send the documents to the admin queue: status pending."""
    _require_editable(profile)
    missing = missing_for_submission(profile, user, store)
    if missing:
        raise IncompleteSubmissionError(missing)
    profile.verification_status = S.PENDING.value
    profile.submitted_at = datetime.now(UTC)
    profile.decided_at = None
    profile.rejection_reason_code = profile.rejection_note = None
    log_event(
        db,
        actor_id=user.id,
        action=AuditAction.VERIFICATION_SUBMITTED,
        after={"lawyer_profile_id": str(profile.id)},
    )


def approve(
    db: Session, profile_id: uuid.UUID, *, admin_id: uuid.UUID
) -> tuple[LawyerProfile, User]:
    """pending -> approved and verified (through ``set_verified``)."""
    _for_review(db, profile_id, admin_id)
    profile, user = set_verified(db, profile_id, True, actor_id=admin_id)
    log_event(
        db,
        actor_id=admin_id,
        action=AuditAction.VERIFICATION_APPROVED,
        after={"lawyer_profile_id": str(profile.id)},
    )
    return profile, user


def reject(
    db: Session,
    profile_id: uuid.UUID,
    *,
    admin_id: uuid.UUID,
    reason_code: RejectionReason,
    note: str | None,
) -> tuple[LawyerProfile, User]:
    """pending -> rejected with a reason the lawyer sees; they may re-upload
    and submit again. The note is never written to the audit log."""
    if note is not None and len(note) > REJECTION_NOTE_MAX:
        raise ValueError(f"note must be at most {REJECTION_NOTE_MAX} characters")
    profile, user = _for_review(db, profile_id, admin_id)
    profile.verification_status = S.REJECTED.value
    profile.decided_at = datetime.now(UTC)
    profile.rejection_reason_code = RejectionReason(reason_code).value
    profile.rejection_note = note
    log_event(
        db,
        actor_id=admin_id,
        action=AuditAction.VERIFICATION_REJECTED,
        after={"lawyer_profile_id": str(profile.id), "reason_code": reason_code},
    )
    # SCRUM-571: the code only; the note is shown on the verification page.
    notify(
        db,
        user.id,
        NotificationType.VERIFICATION_REJECTED,
        TargetType.VERIFICATION,
        profile.id,
        {"reason_code": profile.rejection_reason_code},
    )
    return profile, user


def pending_queue(
    db: Session, *, limit: int, offset: int
) -> list[tuple[LawyerProfile, User]]:
    """Pending lawyers, oldest submission first."""
    stmt = (
        select(LawyerProfile, User)
        .join(User, LawyerProfile.user_id == User.id)
        .where(LawyerProfile.verification_status == S.PENDING.value)
        .order_by(LawyerProfile.submitted_at, LawyerProfile.id)
        .limit(limit)
        .offset(offset)
    )
    return [(profile, user) for profile, user in db.execute(stmt).all()]


def record_doc_view(
    db: Session, *, admin_id: uuid.UUID, profile_id: uuid.UUID, kind: str
) -> None:
    """Every time an admin opens an image (no file data)."""
    log_event(
        db,
        actor_id=admin_id,
        action=AuditAction.VERIFICATION_DOC_VIEWED,
        after={"lawyer_profile_id": str(profile_id), "kind": kind},
    )
