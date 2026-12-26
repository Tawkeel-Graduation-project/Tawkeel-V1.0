"""Deletions that a restored backup must not undo (SCRUM-518).

A backup can hold a user who used delete-my-data afterwards, or verification
images that were purged afterwards. The database records both (``users
.deleted_at`` and audit events), but a restore brings back the older records
too. So ``save_deletion_list`` copies them to a small JSON file kept next to the
backups: ids and times only. ``scripts.deletion_list save`` runs every few
minutes, and ``scripts.restore_database`` applies the file with
``reapply_deletions``.

    {"users": {user id: deleted at}, "images": {lawyer profile id: purged at}}

The list only grows: an entry stays even if the database no longer has it (for
example, right after a restore).
"""

from __future__ import annotations

import fcntl
import json
import os
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.timestamps import as_utc
from app.db.models import AuditEvent, User
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.audit.timeline import SYSTEM_ACTOR_ID
from services.lawyers.verification_purge import ORPHAN
from services.security.deletion import (
    DeletionRefusedError,
    delete_user_personal_data,
    purge_verification_files,
)
from services.security.verification_storage import EncryptedVerificationStore

DeletionList = dict[str, dict[uuid.UUID, datetime]]

# Every one of these is followed by a purge of all the lawyer's images.
IMAGE_PURGES = (
    AuditAction.LAWYER_VERIFIED,
    AuditAction.LAWYER_UNVERIFIED,
    AuditAction.VERIFICATION_DOCUMENTS_PURGED,
)


class DeletionListError(RuntimeError):
    """The deletion list is missing or can't be read."""


def load_deletion_list(path: Path) -> DeletionList:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {
            kind: {
                uuid.UUID(key): as_utc(datetime.fromisoformat(at))
                for key, at in raw[kind].items()
            }
            for kind in ("users", "images")
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DeletionListError(
            f"The deletion list {path} is missing or unreadable"
        ) from exc


def _recorded(db: Session) -> DeletionList:
    users = db.execute(
        select(User.id, User.deleted_at).where(User.deleted_at.is_not(None))
    )
    profile_id = AuditEvent.after["lawyer_profile_id"].astext
    images = db.execute(
        select(profile_id, func.max(AuditEvent.created_at))
        .where(
            AuditEvent.action.in_(IMAGE_PURGES),
            # An orphan purge removes leftovers and keeps the uploads.
            AuditEvent.after["reason"].astext.is_distinct_from(ORPHAN),
        )
        .group_by(profile_id)
    )
    return {
        "users": {key: as_utc(at) for key, at in users},
        "images": {uuid.UUID(key): as_utc(at) for key, at in images},
    }


def save_deletion_list(db: Session, path: Path) -> dict[str, int]:
    """Add what the database records to the file at ``path``; return counts."""
    with path.with_name(f".{path.name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        merged = load_deletion_list(path) if path.exists() else {}
        for kind, entries in _recorded(db).items():
            saved = merged.setdefault(kind, {})
            for key, at in entries.items():
                saved[key] = max(at, saved.get(key, at))
        partial = path.with_name(f".{path.name}.partial")
        partial.unlink(missing_ok=True)
        with os.fdopen(
            os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as out:
            json.dump(
                {
                    kind: {str(key): at.isoformat() for key, at in entries.items()}
                    for kind, entries in merged.items()
                },
                out,
            )
            out.flush()
            os.fsync(out.fileno())
        os.replace(partial, path)
    return {kind: len(entries) for kind, entries in merged.items()}


def reapply_deletions(
    db: Session, store: EncryptedVerificationStore, deletions: DeletionList
) -> tuple[dict[str, int], list[uuid.UUID]]:
    """Delete again whatever the list says was deleted. Returns counts, and the
    users that the deletion rules refuse now: a person must look at those.
    Running it again is harmless. Commits once per user and per lawyer."""
    counts = Counter(
        users_deleted=0, users_not_in_backup=0, images_deleted=0, users_refused=0
    )
    refused = []
    # Oldest first: a lawyer could only be deleted once their clients' open
    # cases were gone.
    for user_id, at in sorted(deletions["users"].items(), key=lambda item: item[1]):
        try:
            result = delete_user_personal_data(db, user_id=user_id, now=at)
        except LookupError:  # registered after the backup
            db.rollback()
            counts["users_not_in_backup"] += 1
            continue
        except DeletionRefusedError:
            db.rollback()
            refused.append(user_id)
            continue
        db.commit()
        counts["users_deleted"] += result.counts["users_anonymized"]
        counts["images_deleted"] += purge_verification_files(result, store)
    for profile_id, at in deletions["images"].items():
        files = store.purge_stored_before(profile_id, at)
        if not files:
            continue
        counts["images_deleted"] += files
        log_event(
            db,
            actor_id=SYSTEM_ACTOR_ID,
            action=AuditAction.VERIFICATION_DOCUMENTS_PURGED,
            after={
                "lawyer_profile_id": str(profile_id),
                "reason": "restore",
                "files": files,
                "document_rows": 0,
            },
        )
        db.commit()
    counts["users_refused"] = len(refused)
    return dict(counts), refused
