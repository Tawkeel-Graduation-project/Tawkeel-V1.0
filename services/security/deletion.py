"""Full-table user data deletion helper covering redaction_placeholders (SCRUM-561)."""

from __future__ import annotations

import uuid

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.db.models import (
    AvailabilityBlock,
    AvailabilitySlot,
    Case,
    Conversation,
    Document,
    LawyerProfile,
    Meeting,
    Message,
    Notification,
    RedactionPlaceholder,
    Request,
    User,
    Workflow,
)
from services.security.verification_storage import EncryptedVerificationStore


def delete_user_personal_data(
    db: Session,
    *,
    user_id: uuid.UUID,
    verification_store: EncryptedVerificationStore | None = None,
) -> dict[str, int]:
    """Delete a user's personal records across all tables, including redaction mappings.

    Append-only ``audit_events`` and ``consents`` are intentionally left intact
    to preserve legal/audit integrity.
    """
    counts: dict[str, int] = {}

    conv_ids = list(
        db.scalars(select(Conversation.id).where(Conversation.user_id == user_id)).all()
    )
    profile = db.scalar(select(LawyerProfile).where(LawyerProfile.user_id == user_id))
    req_filter = (
        or_(Request.client_id == user_id, Request.lawyer_id == profile.id)
        if profile is not None
        else (Request.client_id == user_id)
    )
    req_ids = list(db.scalars(select(Request.id).where(req_filter)).all())

    case_cond = []
    if req_ids:
        case_cond.append(Case.request_id.in_(req_ids))
    if profile is not None:
        case_cond.append(Case.lawyer_id == profile.id)
    case_ids = (
        list(db.scalars(select(Case.id).where(or_(*case_cond))).all())
        if case_cond
        else []
    )

    # 1. Redaction placeholders (no FK, must be deleted explicitly by scope).
    deleted_placeholders = 0
    if conv_ids:
        res = db.execute(
            delete(RedactionPlaceholder).where(
                RedactionPlaceholder.scope_type == "conversation",
                RedactionPlaceholder.scope_id.in_(conv_ids),
            )
        )
        deleted_placeholders += res.rowcount or 0
    if case_ids:
        res = db.execute(
            delete(RedactionPlaceholder).where(
                RedactionPlaceholder.scope_type == "case",
                RedactionPlaceholder.scope_id.in_(case_ids),
            )
        )
        deleted_placeholders += res.rowcount or 0
    counts["redaction_placeholders"] = deleted_placeholders

    # 2. Verification files on disk if lawyer profile exists.
    if profile is not None:
        store = verification_store or EncryptedVerificationStore()
        counts["verification_files"] = store.purge_profile(profile.id)

    # 3. Child records referencing conversations, cases, requests, workflows, users.
    if conv_ids:
        res = db.execute(delete(Message).where(Message.conversation_id.in_(conv_ids)))
        counts["messages"] = res.rowcount or 0

    if req_ids:
        res = db.execute(delete(Meeting).where(Meeting.request_id.in_(req_ids)))
        counts["meetings"] = res.rowcount or 0

    res = db.execute(delete(Notification).where(Notification.user_id == user_id))
    counts["notifications"] = res.rowcount or 0

    doc_cond = [Document.owner_id == user_id]
    if case_ids:
        doc_cond.append(Document.case_id.in_(case_ids))
    res = db.execute(delete(Document).where(or_(*doc_cond)))
    counts["documents"] = res.rowcount or 0

    wf_cond = []
    if case_ids:
        wf_cond.append(Workflow.case_id.in_(case_ids))
    if req_ids:
        wf_cond.append(Workflow.request_id.in_(req_ids))
    if conv_ids:
        wf_cond.append(Workflow.conversation_id.in_(conv_ids))
    if wf_cond:
        res = db.execute(delete(Workflow).where(or_(*wf_cond)))
        counts["workflows"] = res.rowcount or 0

    if req_ids:
        res = db.execute(delete(Request).where(Request.id.in_(req_ids)))
        counts["requests"] = res.rowcount or 0

    if conv_ids:
        res = db.execute(delete(Conversation).where(Conversation.id.in_(conv_ids)))
        counts["conversations"] = res.rowcount or 0

    if case_ids:
        res = db.execute(delete(Case).where(Case.id.in_(case_ids)))
        counts["cases"] = res.rowcount or 0

    if profile is not None:
        res = db.execute(
            delete(AvailabilitySlot).where(AvailabilitySlot.lawyer_id == profile.id)
        )
        counts["availability_slots"] = res.rowcount or 0
        res = db.execute(
            delete(AvailabilityBlock).where(AvailabilityBlock.lawyer_id == profile.id)
        )
        counts["availability_blocks"] = res.rowcount or 0
        res = db.execute(delete(LawyerProfile).where(LawyerProfile.id == profile.id))
        counts["lawyer_profiles"] = res.rowcount or 0

    res = db.execute(delete(User).where(User.id == user_id))
    counts["users"] = res.rowcount or 0
    db.flush()
    return counts
