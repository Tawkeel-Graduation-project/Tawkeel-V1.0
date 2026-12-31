"""Delete a user's personal data (SCRUM-560, story SCRUM-498; coverage SCRUM-561).

``POLICY`` says, for every table linked to a user (a foreign-key path to
``users``, or a redaction scope), whether its rows are deleted, anonymized or
kept, and why. ``uncovered_tables`` lists linked tables missing from it; a test
fails on any, so a new user-linked table must get a policy first.

``delete_user_personal_data`` applies it in the caller's transaction (the
caller commits once, so a failure deletes nothing). The user row stays as an
anonymized tombstone so consents and audit events keep valid foreign keys.
Running it again is harmless. Verification files live on disk, outside the
transaction: purge them with ``purge_verification_files`` after the commit.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import MetaData, and_, delete, exists, or_, select, update
from sqlalchemy.orm import Session

from app.db.models import (
    AuditEvent,
    AvailabilityBlock,
    AvailabilitySlot,
    Case,
    Consent,
    Conversation,
    CreditAccount,
    CreditLedger,
    Document,
    EmailToken,
    GuestSession,
    LawyerProfile,
    LlmUsage,
    Meeting,
    Message,
    Notification,
    RedactionPlaceholder,
    RefreshToken,
    Request,
    User,
    Workflow,
)
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.guest.deletion import delete_guest_session_data
from services.lawyers.verification_states import VerificationStatus
from services.meetings.service import (
    cancel_meetings_of_deleted_lawyer,
    hold_lawyers_of_client,
    tell_lawyers_of_deleted_client,
)
from services.requests.service import decline_sent_requests
from services.requests.states import RequestStatus
from services.security.verification_storage import EncryptedVerificationStore

DELETE, ANONYMIZE, KEEP = "delete", "anonymize", "keep"

POLICY: dict[str, tuple[str, str]] = {
    "users": (
        ANONYMIZE,
        "tombstone: email deleted-<id>@deleted.invalid, no name, no phone, "
        "unusable password, deleted_at set; keeps consents and audit events "
        "valid (password_changed_at stays: a date, not personal data)",
    ),
    "lawyer_profiles": (
        ANONYMIZE,
        "every field emptied and verified false; the row stays because "
        "clients' requests and cases point at it",
    ),
    "availability_slots": (DELETE, "the lawyer's weekly schedule"),
    "availability_blocks": (DELETE, "the lawyer's time off (free-text reason)"),
    "conversations": (
        DELETE,
        "the user's chats; other users' chats about a deleted case lose the link",
    ),
    "messages": (DELETE, "chat text"),
    "workflows": (DELETE, "intake state holds chat text and the summary"),
    "requests": (
        DELETE,
        "client: all their requests; lawyer: pending ones are declined, history "
        "stays (it is the clients' data)",
    ),
    "cases": (DELETE, "cases opened from the client's requests"),
    "documents": (
        DELETE,
        "the user's documents (uploads, contract text, verification) and the "
        "documents of deleted cases",
    ),
    "meetings": (
        DELETE,
        "client: all their meetings, and the lawyer is told the time of a coming "
        "one; lawyer: coming ones are cancelled and the clients told, history stays",
    ),
    "notifications": (
        DELETE,
        "the user's notifications and every notification about a deleted request",
    ),
    "redaction_placeholders": (
        DELETE,
        "the real values behind placeholders of deleted conversations and cases",
    ),
    "consents": (
        KEEP,
        "legal proof without personal data; the link to a deleted request is "
        "set to null",
    ),
    "audit_events": (
        KEEP,
        "no personal values (case-notes text is scrubbed); links to deleted "
        "rows are set to null",
    ),
    "email_tokens": (
        DELETE,
        "pending verification and password reset links (SCRUM-562)",
    ),
    "refresh_tokens": (DELETE, "the user's signed-in sessions (SCRUM-567)"),
    "guest_sessions": (
        DELETE,
        "guest sessions whose chats the user moved into the account (SCRUM-544)",
    ),
    "llm_usage": (ANONYMIZE, "user_id set to null; kept for budget accounting"),
    "credit_accounts": (
        ANONYMIZE,
        "user_id set to null; the balance stays for accounting (SCRUM-542)",
    ),
    "credit_ledger": (
        ANONYMIZE,
        "append-only; linked to the user only through credit_accounts (now "
        "anonymized); admins' notes cleared",
    ),
    "llm_budget_alerts": (KEEP, "team-level spend, not linked to a user"),
}

# lawyer_profiles columns emptied on deletion. Every other column must be in
# PROFILE_KEPT; a test checks the two cover the table (SCRUM-548).
PROFILE_CLEARED = (
    "niches",
    "city",
    "fee_min",
    "fee_max",
    "years_experience",
    "bio",
    "verified_at",
    "verified_by",
    "bar_card_number",
    "rating",
    "submitted_at",
    "decided_at",
    "rejection_reason_code",
    "rejection_note",  # free text from the admin about this lawyer
)
# Kept: keys, the row's age, and the flags reset to "not verified" above.
PROFILE_KEPT = ("id", "user_id", "created_at", "verified", "verification_status")

# Audit actions whose before/after hold free text: scrubbed with their row.
TEXT_BEARING_ACTIONS = (AuditAction.CASE_NOTES_UPDATED.value,)
SCRUBBED = {"scrubbed": "user.data_deleted"}

ADMIN_NOT_DELETABLE = "admin_not_deletable"
OPEN_CASES = "open_cases"
REFUSAL_MESSAGES = {
    ADMIN_NOT_DELETABLE: "Admin accounts cannot delete themselves.",
    OPEN_CASES: "Close or hand over your open cases first.",
}


class DeletionRefusedError(Exception):
    """The account cannot delete its data now (HTTP 409)."""

    def __init__(self, code: str) -> None:
        super().__init__(REFUSAL_MESSAGES[code])
        self.code = code


@dataclass
class DeletionResult:
    counts: dict[str, int] = field(default_factory=dict)
    lawyer_profile_id: uuid.UUID | None = None


def user_linked_tables(metadata: MetaData) -> set[str]:
    """Tables with a foreign-key path to ``users``, plus redaction-scoped ones
    (``scope_type`` + ``scope_id`` point at conversations or cases)."""
    linked = {"users"}
    changed = True
    while changed:
        changed = False
        for table in metadata.tables.values():
            if table.name in linked:
                continue
            targets = {fk.column.table.name for fk in table.foreign_keys}
            scoped = {"scope_type", "scope_id"} <= set(table.columns.keys())
            if targets & linked or scoped:
                linked.add(table.name)
                changed = True
    return linked


def uncovered_tables(metadata: MetaData) -> set[str]:
    """User-linked tables that ``POLICY`` does not mention."""
    return user_linked_tables(metadata) - POLICY.keys()


def open_case_exists(db: Session, profile_id: uuid.UUID) -> bool:
    """An accepted request of this lawyer whose case is still open."""
    return bool(
        db.scalar(
            select(
                exists().where(
                    Request.lawyer_id == profile_id,
                    Request.status == RequestStatus.ACCEPTED.value,
                    Case.request_id == Request.id,
                    Case.status == "open",
                )
            )
        )
    )


def _ids(db: Session, query) -> list[uuid.UUID]:
    return list(db.scalars(query).all())


def delete_user_personal_data(
    db: Session, *, user_id: uuid.UUID, now: datetime | None = None
) -> DeletionResult:
    """Apply ``POLICY`` to ``user_id`` in the caller's transaction.

    Raises:
        LookupError: no such user.
        DeletionRefusedError: an admin, or a lawyer with an open case.
    """
    now = now or datetime.now(UTC)
    # The profile first: the lock order in services.requests.service.
    profile = db.scalar(
        select(LawyerProfile).where(LawyerProfile.user_id == user_id).with_for_update()
    )
    if profile is None:
        hold_lawyers_of_client(db, user_id)
    # Read again under the lock: an empty name in the copy the request signed in
    # with would hide one saved since, and leave it behind (SCRUM-560).
    user = db.get(User, user_id, with_for_update=True, populate_existing=True)
    if user is None:
        raise LookupError("No such user")
    if user.role == "admin":
        raise DeletionRefusedError(ADMIN_NOT_DELETABLE)
    if profile is not None and open_case_exists(db, profile.id):
        raise DeletionRefusedError(OPEN_CASES)
    if profile is not None:
        # And their clients before anything they share is touched: a client
        # deleting their data now needs the same requests and notifications.
        db.execute(
            select(User.id)
            .where(
                User.id.in_(
                    select(Request.client_id).where(Request.lawyer_id == profile.id)
                )
            )
            .with_for_update(read=True, key_share=True)
        )

    counts: dict[str, int] = {}

    def run(key: str, statement) -> None:
        counts[key] = counts.get(key, 0) + (db.execute(statement).rowcount or 0)

    conv_ids = _ids(db, select(Conversation.id).where(Conversation.user_id == user_id))
    req_ids = _ids(db, select(Request.id).where(Request.client_id == user_id))
    case_ids = _ids(db, select(Case.id).where(Case.request_id.in_(req_ids)))
    wf_ids = _ids(
        db,
        select(Workflow.id).where(
            or_(
                Workflow.conversation_id.in_(conv_ids),
                Workflow.request_id.in_(req_ids),
                Workflow.case_id.in_(case_ids),
            )
        ),
    )

    # 0. Guest sessions this user claimed. First: it expires loaded objects, and
    # the lock order is user, guest session, conversations, as in the claim.
    for session_id in _ids(
        db, select(GuestSession.id).where(GuestSession.claimed_by_user_id == user_id)
    ):
        for key, count in delete_guest_session_data(session_id, db).items():
            counts[key] = counts.get(key, 0) + count

    # 1. Kept rows that point at rows about to go: scrub text, unlink.
    linked_to_deleted = or_(
        AuditEvent.case_id.in_(case_ids),
        AuditEvent.request_id.in_(req_ids),
        AuditEvent.workflow_id.in_(wf_ids),
    )
    run(
        "audit_events_scrubbed",
        update(AuditEvent)
        .where(linked_to_deleted, AuditEvent.action.in_(TEXT_BEARING_ACTIONS))
        .values(before=None, after=SCRUBBED),
    )
    for column, ids in (
        (AuditEvent.case_id, case_ids),
        (AuditEvent.request_id, req_ids),
        (AuditEvent.workflow_id, wf_ids),
    ):
        run(
            "audit_events_unlinked",
            update(AuditEvent).where(column.in_(ids)).values({column.key: None}),
        )
    run(
        "consents_unlinked",
        update(Consent).where(Consent.request_id.in_(req_ids)).values(request_id=None),
    )

    # 2. Leaves first.
    run("email_tokens", delete(EmailToken).where(EmailToken.user_id == user_id))
    run("refresh_tokens", delete(RefreshToken).where(RefreshToken.user_id == user_id))
    run(
        "notifications",
        delete(Notification).where(
            or_(Notification.user_id == user_id, Notification.request_id.in_(req_ids))
        ),
    )
    tell_lawyers_of_deleted_client(db, user_id, now=now)
    run("meetings", delete(Meeting).where(Meeting.request_id.in_(req_ids)))
    run(
        "documents",
        delete(Document).where(
            or_(Document.owner_id == user_id, Document.case_id.in_(case_ids))
        ),
    )
    run(
        "redaction_placeholders",
        delete(RedactionPlaceholder).where(
            or_(
                and_(
                    RedactionPlaceholder.scope_type == "conversation",
                    RedactionPlaceholder.scope_id.in_(conv_ids),
                ),
                and_(
                    RedactionPlaceholder.scope_type == "case",
                    RedactionPlaceholder.scope_id.in_(case_ids),
                ),
            )
        ),
    )
    run("messages", delete(Message).where(Message.conversation_id.in_(conv_ids)))

    # 3. Break the request <-> workflow and conversation <-> case circles.
    db.execute(
        update(Request)
        .where(Request.id.in_(req_ids))
        .values(intake_id=None, conversation_id=None)
    )
    run(
        "other_conversations_unlinked",
        update(Conversation)
        .where(Conversation.case_id.in_(case_ids), Conversation.user_id != user_id)
        .values(case_id=None),
    )
    db.execute(
        update(Conversation).where(Conversation.id.in_(conv_ids)).values(case_id=None)
    )

    # 4. Then the rows they hung from.
    run("workflows", delete(Workflow).where(Workflow.id.in_(wf_ids)))
    run("cases", delete(Case).where(Case.id.in_(case_ids)))
    run("requests", delete(Request).where(Request.id.in_(req_ids)))
    run("conversations", delete(Conversation).where(Conversation.id.in_(conv_ids)))
    run(
        "llm_usage_anonymized",
        update(LlmUsage).where(LlmUsage.user_id == user_id).values(user_id=None),
    )
    accounts = select(CreditAccount.id).where(CreditAccount.user_id == user_id)
    run(
        "credit_notes_cleared",  # the only change the ledger trigger allows
        update(CreditLedger)
        .where(CreditLedger.account_id.in_(accounts), CreditLedger.note.is_not(None))
        .values(note=None),
    )
    run(
        "credit_accounts_anonymized",
        update(CreditAccount)
        .where(CreditAccount.user_id == user_id)
        .values(user_id=None),
    )

    # 5. A lawyer: pending requests declined (clients can send again),
    # schedule deleted, profile emptied. Their clients' history stays.
    if profile is not None:
        # Declined by the system, as for an unverify (SCRUM-550).
        pending = decline_sent_requests(db, profile.id, actor_id=user_id)
        counts["requests_declined"] = len(pending)
        counts["meetings_cancelled"] = cancel_meetings_of_deleted_lawyer(
            db, profile, now=now
        )
        run(
            "availability_slots",
            delete(AvailabilitySlot).where(AvailabilitySlot.lawyer_id == profile.id),
        )
        run(
            "availability_blocks",
            delete(AvailabilityBlock).where(AvailabilityBlock.lawyer_id == profile.id),
        )
        for name in PROFILE_CLEARED:
            setattr(profile, name, None)
        profile.verified = False
        profile.verification_status = VerificationStatus.NOT_SUBMITTED.value
        counts["lawyer_profiles_anonymized"] = 1

    # 6. One audit event (counts only), then the tombstone.
    already_deleted = user.deleted_at is not None
    if not already_deleted or any(counts.values()):
        log_event(
            db,
            actor_id=user_id,
            action=AuditAction.USER_DATA_DELETED,
            after={"counts": dict(sorted(counts.items()))},
        )
    user.email = f"deleted-{user.id}@deleted.invalid"
    user.full_name = None
    user.phone = None
    user.password_hash = "!deleted"  # not an Argon2 hash: never verifies
    user.deleted_at = user.deleted_at or now.astimezone(UTC).replace(tzinfo=None)
    counts["users_anonymized"] = 0 if already_deleted else 1
    db.flush()
    return DeletionResult(counts, profile.id if profile is not None else None)


def purge_verification_files(
    result: DeletionResult, store: EncryptedVerificationStore | None = None
) -> int:
    """Overwrite and remove a deleted lawyer's ID and selfie files. Call it
    after the commit: files cannot be rolled back."""
    if result.lawyer_profile_id is None:
        return 0
    return (store or EncryptedVerificationStore()).purge_profile(
        result.lawyer_profile_id
    )
