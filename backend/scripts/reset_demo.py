"""Return the demo accounts to a clean state between rehearsals (SCRUM-443).

Run from backend/, with DATABASE_URL and DEMO_PASSWORD set:

    uv run python -m scripts.reset_demo --dry-run   # count, change nothing
    uv run python -m scripts.reset_demo
    uv run python -m scripts.reset_demo --yes       # a remote database: also asks
                                                    # you to type its name

Deletes what the demo accounts produced (chats, claimed guest sessions, intakes,
requests, cases and their notes, meetings, documents, notifications), then restores
the accounts as ``scripts.seed --demo`` does. ``RESET_RULES`` says what happens to
every table linked to a user; a test fails when a new one is missing.

Only demo accounts are touched (``scripts.demo_data``: fixed id and email). A
request between a demo account and a real person is that person's data too: it
is kept, with its case, chat and history, and reported. Everything runs in one
transaction, so a failure changes nothing.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from dataclasses import dataclass, field

from services.credits.service import restore_allowance
from services.security.deletion import SCRUBBED, TEXT_BEARING_ACTIONS
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import (
    AuditEvent,
    Case,
    Consent,
    Conversation,
    Document,
    EmailToken,
    GuestSession,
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
from scripts.demo_data import (
    DEMO_PROFILE_IDS,
    DEMO_USER_IDS,
    DemoSetupError,
    database_name,
    database_url,
    demo_password,
    describe_database,
    ensure_demo_accounts,
    find_demo_users,
    is_local_database,
    make_engine,
    report_failure,
)

# Every table linked to a user (services.security.deletion.user_linked_tables).
RESET_RULES: dict[str, str] = {
    "users": "restored to the starting values",
    "lawyer_profiles": "restored to the starting values",
    "availability_slots": "restored to the starting values",
    "availability_blocks": "deleted: the demo lawyers start with no time off",
    "conversations": "deleted",
    "messages": "deleted",
    "workflows": "deleted",
    "requests": "deleted when both sides are demo accounts",
    "cases": "deleted with their request",
    "documents": "deleted",
    "meetings": "deleted with their request",
    "notifications": "deleted",
    "redaction_placeholders": "deleted with their conversation or case",
    "email_tokens": "deleted",
    "refresh_tokens": "deleted; the demo accounts are signed out everywhere",
    "guest_sessions": "deleted when a demo account claimed them",
    "consents": "kept (append-only); the link to a deleted request is cleared",
    "audit_events": (
        "kept (append-only); links to deleted rows are cleared and case-note "
        "text is scrubbed"
    ),
    "llm_usage": "kept for the budget; unlinked, so the daily limit starts again",
    "credit_accounts": "kept; the balance is back at the month's allowance",
    "credit_ledger": "kept (append-only); the credits given back are a new row",
}


@dataclass
class ResetResult:
    counts: dict[str, int] = field(default_factory=dict)
    created: int = 0
    # Requests between a demo account and a real person, left alone.
    kept_requests: int = 0


def reset_demo(session: Session, password: str) -> ResetResult:
    """Clean and restore the demo accounts. The caller commits (or rolls back)."""
    find_demo_users(session)  # refuses before anything changes
    result = ResetResult()

    def ids(query) -> set:
        return {value for value in session.scalars(query) if value is not None}

    def run(key: str, statement) -> None:
        changed = session.execute(statement).rowcount or 0
        result.counts[key] = result.counts.get(key, 0) + changed

    by_demo = Request.client_id.in_(DEMO_USER_IDS)
    to_demo = Request.lawyer_id.in_(DEMO_PROFILE_IDS)
    requests = ids(select(Request.id).where(by_demo, to_demo))
    kept = ids(select(Request.id).where(or_(by_demo, to_demo))) - requests
    cases = ids(select(Case.id).where(Case.request_id.in_(requests)))
    kept_cases = ids(select(Case.id).where(Case.request_id.in_(kept)))
    result.kept_requests = len(kept)

    # What a kept request still needs: its intake and its chats.
    kept_workflows = ids(select(Request.intake_id).where(Request.id.in_(kept))) | ids(
        select(Workflow.id).where(
            or_(Workflow.request_id.in_(kept), Workflow.case_id.in_(kept_cases))
        )
    )
    kept_conversations = (
        ids(select(Request.conversation_id).where(Request.id.in_(kept)))
        | ids(select(Workflow.conversation_id).where(Workflow.id.in_(kept_workflows)))
        | ids(select(Conversation.id).where(Conversation.case_id.in_(kept_cases)))
    )
    conversations = (
        ids(select(Conversation.id).where(Conversation.user_id.in_(DEMO_USER_IDS)))
        - kept_conversations
    )
    workflows = (
        ids(
            select(Workflow.id).where(
                or_(
                    Workflow.conversation_id.in_(conversations),
                    Workflow.request_id.in_(requests),
                    Workflow.case_id.in_(cases),
                )
            )
        )
        - kept_workflows
    )

    # 1. Kept rows that point at rows about to go: scrub text, unlink.
    run(
        "audit_events scrubbed",
        update(AuditEvent)
        .where(
            or_(AuditEvent.case_id.in_(cases), AuditEvent.request_id.in_(requests)),
            AuditEvent.action.in_(TEXT_BEARING_ACTIONS),
        )
        .values(before=None, after=SCRUBBED),
    )
    for column, gone in (
        (AuditEvent.case_id, cases),
        (AuditEvent.request_id, requests),
        (AuditEvent.workflow_id, workflows),
    ):
        run(
            "audit_events unlinked",
            update(AuditEvent).where(column.in_(gone)).values({column.key: None}),
        )
    run(
        "consents unlinked",
        update(Consent).where(Consent.request_id.in_(requests)).values(request_id=None),
    )
    run(
        "llm_usage unlinked",
        update(LlmUsage)
        .where(LlmUsage.user_id.in_(DEMO_USER_IDS))
        .values(user_id=None),
    )

    result.counts["credits given back"] = sum(
        restore_allowance(
            session, user_id, idempotency_key=f"demo-reset:{uuid.uuid4()}"
        )
        for user_id in DEMO_USER_IDS
    )

    # 2. Leaves first. Only rows owned by demo accounts: a real person's row
    # pointing at them would stop the transaction, not be deleted.
    run("email_tokens", delete(EmailToken).where(EmailToken.user_id.in_(DEMO_USER_IDS)))
    # An ended session is recognised by its refresh-token rows, so deleting them
    # would revive its access tokens. The new stamp ends those too (SCRUM-567).
    session.execute(
        update(User)
        .where(
            User.id.in_(DEMO_USER_IDS),
            User.id.in_(select(RefreshToken.user_id)),
        )
        .values(password_changed_at=func.clock_timestamp())
    )
    run(
        "refresh_tokens",
        delete(RefreshToken).where(RefreshToken.user_id.in_(DEMO_USER_IDS)),
    )
    # A claim moved the chats to the account (SCRUM-544): only the ended session
    # is left here. An unclaimed session belongs to nobody known, so it stays.
    run(
        "guest_sessions",
        delete(GuestSession).where(GuestSession.claimed_by_user_id.in_(DEMO_USER_IDS)),
    )
    run(
        "notifications",
        delete(Notification).where(Notification.user_id.in_(DEMO_USER_IDS)),
    )
    run("meetings", delete(Meeting).where(Meeting.request_id.in_(requests)))
    run(
        "documents",
        delete(Document).where(
            Document.owner_id.in_(DEMO_USER_IDS),
            or_(Document.case_id.is_(None), Document.case_id.not_in(kept_cases)),
        ),
    )
    run(
        "redaction_placeholders",
        delete(RedactionPlaceholder).where(
            or_(
                and_(
                    RedactionPlaceholder.scope_type == "conversation",
                    RedactionPlaceholder.scope_id.in_(conversations),
                ),
                and_(
                    RedactionPlaceholder.scope_type == "case",
                    RedactionPlaceholder.scope_id.in_(cases),
                ),
            )
        ),
    )
    run("messages", delete(Message).where(Message.conversation_id.in_(conversations)))

    # 3. Break the request <-> workflow and conversation <-> case circles.
    session.execute(
        update(Request)
        .where(Request.id.in_(requests))
        .values(intake_id=None, conversation_id=None)
    )
    session.execute(
        update(Conversation)
        .where(Conversation.user_id.in_(DEMO_USER_IDS), Conversation.case_id.in_(cases))
        .values(case_id=None)
    )
    session.execute(
        update(Workflow)
        .where(Workflow.id.in_(kept_workflows), Workflow.request_id.in_(requests))
        .values(request_id=None)
    )
    session.execute(
        update(Workflow)
        .where(Workflow.id.in_(kept_workflows), Workflow.case_id.in_(cases))
        .values(case_id=None)
    )

    # 4. Then the rows they hung from.
    run("workflows", delete(Workflow).where(Workflow.id.in_(workflows)))
    run("cases", delete(Case).where(Case.id.in_(cases)))
    run("requests", delete(Request).where(Request.id.in_(requests)))
    run("conversations", delete(Conversation).where(Conversation.id.in_(conversations)))

    session.expire_all()
    result.created = ensure_demo_accounts(session, password)
    return result


def _confirm_remote(url: str) -> None:
    """Someone at a keyboard types the database's name, or nothing happens."""
    name = database_name(url)
    if not name:
        raise DemoSetupError("DATABASE_URL must name the database.")
    try:
        typed = input("Type the name of the database to reset it: ")
    except EOFError:
        typed = ""
    if typed.strip() != name:
        raise DemoSetupError("The name does not match.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.reset_demo",
        description="Return the demo accounts to a clean state.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="count the rows, change nothing"
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="allow a database that is not local, after typing its name",
    )
    args = parser.parse_args(argv)
    try:
        password = demo_password()
        url = database_url()
        print(f"Database: {describe_database(url)}")
        if not (args.dry_run or is_local_database(url)):
            if not args.yes:
                raise DemoSetupError(
                    "This database is not local. Check the name above, then run "
                    "again with --yes."
                )
            _confirm_remote(url)
        with Session(make_engine(url)) as session:
            result = reset_demo(session, password)
            if args.dry_run:
                session.rollback()
            else:
                session.commit()
    except DemoSetupError as exc:
        print(f"Demo reset refused: {exc}", file=sys.stderr)
        return 2
    except SQLAlchemyError as exc:
        return report_failure("Demo reset", exc)

    for name, count in result.counts.items():
        print(f"  {name}: {count}")
    print(f"  accounts created: {result.created}")
    if result.kept_requests:
        print(
            f"Warning: {result.kept_requests} request(s) between a demo account and "
            "a real user were left alone and still show in the demo account."
        )
    print("Dry run: nothing was changed." if args.dry_run else "Demo reset finished.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
