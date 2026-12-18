"""Delete verification images once they are no longer needed (SCRUM-556).

Run by ``python -m scripts.purge_verification_documents``. Idempotent and safe
to run often. It deletes, for each lawyer, every image file and verification
Document row when:

- ``approved``: the review is done (approval purges right after its commit;
  this catches anything left, e.g. a failed delete);
- ``rejected_expired``: rejected more than VERIFICATION_REJECTED_RETENTION_DAYS
  ago without submitting again; the lawyer must upload everything again;
- ``deleted``: the user deleted their data;
- ``orphan``: a folder with no lawyer profile, a stray or half-written file, or
  a Document row whose file is gone.

Pending and not-yet-submitted uploads are never touched (only their orphans).
Each profile is locked while it is checked and purged, so an upload or a
decision can't slip in between. One audit event per purged profile, by the
system actor: the profile id, the reason and counts, nothing else.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db.models import Document, LawyerProfile, User
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.audit.timeline import SYSTEM_ACTOR_ID
from services.lawyers.verification_states import VerificationStatus
from services.security.verification_storage import (
    DOC_TYPE_KINDS,
    VERIFICATION_DOC_TYPES,
    EncryptedVerificationStore,
)

APPROVED, REJECTED_EXPIRED, DELETED, ORPHAN = (
    "approved",
    "rejected_expired",
    "deleted",
    "orphan",
)


def _uuid(name: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(name)
    except ValueError:
        return None


def _reason(profile: LawyerProfile, user: User, cutoff: datetime) -> str | None:
    """Why every image of this lawyer goes, or None to keep them."""
    if user.deleted_at is not None:
        return DELETED
    if profile.verification_status == VerificationStatus.APPROVED:
        return APPROVED
    if profile.verification_status == VerificationStatus.REJECTED and (
        profile.decided_at is None or profile.decided_at <= cutoff
    ):
        return REJECTED_EXPIRED
    return None


def _doc_rows(db: Session, owner_id: uuid.UUID | None = None):
    stmt = select(Document.id, Document.owner_id, Document.type).where(
        Document.type.in_(VERIFICATION_DOC_TYPES)
    )
    if owner_id is not None:
        stmt = stmt.where(Document.owner_id == owner_id)
    return db.execute(stmt).all()


def purge_verification_documents(
    db: Session,
    store: EncryptedVerificationStore,
    *,
    now: datetime,
    retention_days: int,
    dry_run: bool = False,
) -> dict[str, int]:
    """Purge what the rules above say; return counts only. ``dry_run`` counts
    what would go and changes nothing. Commits once per purged profile."""
    cutoff = now - timedelta(days=retention_days)
    counts: Counter[str] = Counter()

    # Candidates: every folder in the store, and the owners of verification
    # Document rows (rows can exist without a file).
    entries = store.entries()
    profile_ids = {pid for name in entries if (pid := _uuid(name))}
    owners = {owner for _, owner, _ in _doc_rows(db)}
    profile_ids |= set(
        db.scalars(select(LawyerProfile.id).where(LawyerProfile.user_id.in_(owners)))
    )

    for name in entries:
        if _uuid(name) is None:  # not a profile's folder at all
            counts["files"] += store.count(name)
            counts["profiles_orphan"] += 1
            if not dry_run:
                store.purge_entry(name)

    for profile_id in sorted(profile_ids):
        row = db.execute(
            select(LawyerProfile, User)
            .join(User, LawyerProfile.user_id == User.id)
            .where(LawyerProfile.id == profile_id)
            .with_for_update(of=LawyerProfile)
        ).first()
        name = str(profile_id)
        if row is None:  # a folder left by a profile that no longer exists
            reason, files = ORPHAN, store.count(name)
            rows = []
            if files and not dry_run:
                store.purge_entry(name)
        else:
            profile, user = row
            reason = _reason(profile, user, cutoff)
            rows = _doc_rows(db, user.id)
            if reason is not None:  # everything goes
                files = store.count(name)
                if not dry_run:
                    store.purge_entry(name)
            else:  # keep the uploads; only half-written files and dead rows go
                reason = ORPHAN
                files = store.count(name, unknown_only=True)
                rows = [
                    r
                    for r in rows
                    if not store.exists(profile.id, DOC_TYPE_KINDS[r.type])
                ]
                if files and not dry_run:
                    store.purge_entry(name, unknown_only=True)
        if not files and not rows:
            db.rollback()  # releases the lock
            continue
        counts[f"profiles_{reason}"] += 1
        counts["files"] += files
        counts["document_rows"] += len(rows)
        if dry_run:
            db.rollback()
            continue
        if rows:
            db.execute(delete(Document).where(Document.id.in_([r.id for r in rows])))
        log_event(
            db,
            actor_id=SYSTEM_ACTOR_ID,
            action=AuditAction.VERIFICATION_DOCUMENTS_PURGED,
            after={
                "lawyer_profile_id": name,
                "reason": reason,
                "files": files,
                "document_rows": len(rows),
            },
        )
        db.commit()
    return dict(sorted(counts.items()))
