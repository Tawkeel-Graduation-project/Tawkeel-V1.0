"""Canonical action vocabulary for the append-only audit trail.

Every audit event must use one of these action identifiers. Do not invent
ad-hoc action strings outside this module.
"""

from enum import StrEnum


class AuditAction(StrEnum):
    """Defined audit event types covering AI and human actions."""

    # AI-generated proposals (case prep, drafts, intake summaries)
    AI_PROPOSAL_GENERATED = "ai.proposal_generated"

    # AI tool invocations within agentic workflows
    AI_TOOL_CALL = "ai.tool_call"

    # Outbound LLM PII redaction (SCRUM-483): records kinds only, never values
    LLM_PII_REDACTED = "llm.pii_redacted"

    # Human approval lifecycle
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_APPROVED = "approval.approved"
    APPROVAL_REJECTED = "approval.rejected"

    # Client edits the intake summary before approving it (C6, SCRUM-342)
    SUMMARY_EDITED = "summary.edited"

    # Request state transitions (C8, C9)
    REQUEST_CREATED = "request.created"
    REQUEST_ACCEPTED = "request.accepted"
    REQUEST_DECLINED = "request.declined"
    REQUEST_CANCELLED = "request.cancelled"
    REQUEST_EXPIRED = "request.expired"

    # Case lifecycle (L6)
    CASE_CREATED = "case.created"
    CASE_NOTES_UPDATED = "case.notes_updated"
    CASE_CLOSED = "case.closed"

    # Meetings (SCRUM-381, SCRUM-506): the meeting's id, times and status only
    MEETING_BOOKED = "meeting.booked"
    MEETING_CANCELLED = "meeting.cancelled"

    # Workflow lifecycle
    WORKFLOW_STARTED = "workflow.started"
    WORKFLOW_TRANSITION = "workflow.transition"
    WORKFLOW_COMPLETED = "workflow.completed"
    WORKFLOW_INVALID_TRANSITION = "workflow.invalid_transition"

    # Client stopped answering the intake agent (SCRUM-337)
    INTAKE_ABANDONED = "intake.abandoned"

    # Lawyer edited their profile; field names only (SCRUM-350)
    PROFILE_UPDATED = "profile.updated"

    # An admin verified / unverified a lawyer (SCRUM-350)
    LAWYER_VERIFIED = "lawyer.verified"
    LAWYER_UNVERIFIED = "lawyer.unverified"

    # Verification review (SCRUM-548): ids, kinds and reason codes only, never
    # the image bytes or the rejection note
    VERIFICATION_SUBMITTED = "verification.submitted"
    VERIFICATION_APPROVED = "verification.approved"
    VERIFICATION_REJECTED = "verification.rejected"
    VERIFICATION_DOC_VIEWED = "verification.doc_viewed"
    # The purge job deleted a lawyer's images (SCRUM-556): reason and counts
    VERIFICATION_DOCUMENTS_PURGED = "verification.documents_purged"

    # A lawyer changed weekly slots or time off; counts only (SCRUM-378)
    AVAILABILITY_UPDATED = "availability.updated"

    # The user deleted their data; row counts only (SCRUM-560)
    USER_DATA_DELETED = "user.data_deleted"
    # Account settings (SCRUM-565): changed field names only, never values
    ACCOUNT_UPDATED = "account.updated"
    ACCOUNT_PASSWORD_CHANGED = "account.password_changed"
    # Emailed links (SCRUM-562): no values, never the token, link or password
    ACCOUNT_EMAIL_VERIFIED = "account.email_verified"
    ACCOUNT_PASSWORD_RESET = "account.password_reset"
    # An admin granted free questions (SCRUM-542): the user and the amount only
    CREDITS_GRANTED = "credits.granted"
    # A used refresh token came back, so its session was revoked (SCRUM-567):
    # family and token ids only, never the token
    AUTH_REFRESH_TOKEN_REUSED = "auth.refresh_token_reused"
    # The same within the grace period: refused, but the session goes on
    AUTH_REFRESH_GRACE_USED = "auth.refresh_grace_used"
    # A guest's chats moved into the user's account (SCRUM-544): ids and counts
    GUEST_SESSION_CLAIMED = "guest.session_claimed"


# Actions that may be logged by the system actor (UUID zero)
SYSTEM_ACTIONS = frozenset(
    {
        AuditAction.REQUEST_EXPIRED,
        AuditAction.LLM_PII_REDACTED,
        AuditAction.VERIFICATION_DOCUMENTS_PURGED,
        AuditAction.LAWYER_UNVERIFIED,  # scripts.lock_seed_accounts
    }
)

# All valid action values as a set for quick validation
VALID_ACTIONS = frozenset(action.value for action in AuditAction)
