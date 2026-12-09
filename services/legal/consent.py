"""Consent records (SCRUM-558): append-only, one row per acceptance.

A row stores the document type, its version, the SHA-256 of the exact text
shown, when it was accepted, and the request it is about (share_summary).
Rows are never updated (a database trigger enforces it). The caller commits.
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Consent
from services.legal.registry import ACCOUNT_DOCS, CURRENT, check_current


def record_consent(
    db: Session,
    user_id: uuid.UUID,
    doc: str,
    version: str | None = None,
    *,
    request_id: uuid.UUID | None = None,
    accepted_at: datetime | None = None,
) -> Consent:
    """Record that the user accepted the current ``doc`` (StaleVersionError if
    ``version`` is not current). ``accepted_at`` is naive UTC; default now()."""
    text = check_current(doc, version)
    consent = Consent(
        user_id=user_id,
        request_id=request_id,
        type=doc,
        document_version=text.version,
        document_sha256=text.sha256,
    )
    if accepted_at is not None:
        consent.consented_at = accepted_at
    db.add(consent)
    db.flush()
    return consent


def accepted_current(db: Session, user_id: uuid.UUID, doc: str) -> Consent | None:
    """The user's acceptance of the current version of ``doc``, if any."""
    return db.scalar(
        select(Consent)
        .where(
            Consent.user_id == user_id,
            Consent.type == doc,
            Consent.document_version == CURRENT[doc],
        )
        .order_by(Consent.consented_at.desc())
        .limit(1)
    )


def missing_account_consents(db: Session, user_id: uuid.UUID) -> list[str]:
    """Which of terms/privacy the user still has to accept (current versions)."""
    accepted = set(
        db.scalars(
            select(Consent.type).where(
                Consent.user_id == user_id,
                Consent.type.in_(ACCOUNT_DOCS),
                Consent.document_version.in_([CURRENT[d] for d in ACCOUNT_DOCS]),
            )
        ).all()
    )
    return [doc for doc in ACCOUNT_DOCS if doc not in accepted]


def user_consents(db: Session, user_id: uuid.UUID) -> list[Consent]:
    """All the user's consent records, newest first."""
    return list(
        db.scalars(
            select(Consent)
            .where(Consent.user_id == user_id)
            .order_by(Consent.consented_at.desc(), Consent.id)
        ).all()
    )
