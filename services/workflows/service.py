"""Workflow execution service: creation, persistence, and state transitions."""

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import User, Workflow
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.workflows.states import (
    InvalidTransitionError,
    WorkflowKind,
    WorkflowStatus,
    can_transition,
    ensure_transition,
)

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = (
    WorkflowStatus.PENDING.value,
    WorkflowStatus.RUNNING.value,
    WorkflowStatus.AWAITING_APPROVAL.value,
)


class WorkflowNotFoundError(Exception):
    """Raised when an operation refers to a non-existent workflow run."""


def create_run(
    session: Session,
    kind: str,
    *,
    case_id: uuid.UUID | None = None,
    request_id: uuid.UUID | None = None,
    conversation_id: uuid.UUID | None = None,
    state: dict | None = None,
) -> Workflow:
    """Add a new workflow run in the 'pending' status. The caller commits."""
    kind = WorkflowKind(kind)  # raises ValueError for an unknown kind
    run = Workflow(
        kind=kind.value,
        status=WorkflowStatus.PENDING.value,
        case_id=case_id,
        request_id=request_id,
        conversation_id=conversation_id,
        state=state or {},
    )
    session.add(run)
    session.flush()
    return run


def get_run(
    session: Session,
    run_id: uuid.UUID,
    *,
    lock: bool = False,
    lock_actor_id: uuid.UUID | None = None,
) -> Workflow:
    """Fetch a single workflow run by ID, optionally acquiring a row lock.

    ``lock_actor_id``: the user whose change is about to be logged. Their row is
    locked first, also without ``lock`` (the lock order in
    ``services.requests.service``).
    """
    if lock_actor_id is not None:
        # KEY SHARE, as the audit event's foreign key takes: waits for a deletion
        # of this user, and briefly for their login, refresh or emailed link.
        session.execute(
            select(User.id)
            .where(User.id == lock_actor_id)
            .with_for_update(read=True, key_share=True)
        )
    stmt = select(Workflow).where(Workflow.id == run_id)
    if lock:
        stmt = stmt.with_for_update()
    run = session.scalars(stmt).one_or_none()
    if run is None:
        raise WorkflowNotFoundError(f"Workflow run {run_id} not found")
    return run


def transition(
    session: Session,
    run_id: uuid.UUID,
    target: str,
    *,
    state_patch: dict | None = None,
    actor_id: uuid.UUID | None = None,
) -> Workflow:
    """Move a run to `target` if the state machine rules allow it, and commit."""
    run = get_run(session, run_id, lock=True, lock_actor_id=actor_id)
    current = run.status

    if not can_transition(run.kind, current, target):
        logger.warning(
            "Invalid workflow transition: run=%s kind=%s %s -> %s",
            run.id,
            run.kind,
            current,
            target,
        )
        if actor_id is not None:
            log_event(
                session,
                actor_id=actor_id,
                action=AuditAction.WORKFLOW_INVALID_TRANSITION,
                case_id=run.case_id,
                workflow_id=run.id,
                before={"run_id": str(run.id), "status": current},
                after={"attempted_status": str(target)},
            )
            session.commit()
        else:
            session.rollback()  # releases the row lock
        raise InvalidTransitionError(run.kind, current, str(target))

    apply_transition(session, run, target, state_patch=state_patch, actor_id=actor_id)
    session.commit()
    session.refresh(run)
    return run


def apply_transition(
    session: Session,
    run: Workflow,
    target: str,
    *,
    state_patch: dict | None = None,
    actor_id: uuid.UUID | None = None,
) -> Workflow:
    """Validate and apply a transition in the caller's transaction (no commit).

    Use this when the transition must land atomically with other writes; the
    caller should hold the row lock (``get_run(..., lock=True)``).

    Raises:
        InvalidTransitionError: the move is not allowed for this kind.
    """
    current = run.status
    ensure_transition(run.kind, current, target)

    state = dict(run.state or {})
    state.update(state_patch or {})
    state["history"] = [
        *state.get("history", []),
        {
            "from": current,
            "to": WorkflowStatus(target).value,
            "at": datetime.now(UTC).isoformat(),
        },
    ]

    run.status = WorkflowStatus(target).value
    run.state = state  # a new dict, so SQLAlchemy tracks the change

    if actor_id is not None:
        log_event(
            session,
            actor_id=actor_id,
            action=AuditAction.WORKFLOW_TRANSITION,
            case_id=run.case_id,
            workflow_id=run.id,
            before={"status": current},
            after={"status": run.status},
        )
    return run


def resume(session: Session, run_id: uuid.UUID) -> Workflow:
    """Load a saved run so the agent can continue from its status and state."""
    return get_run(session, run_id)


def list_resumable(session: Session) -> list[Workflow]:
    """Return all unfinished runs, e.g. to resume work after a server restart."""
    stmt = select(Workflow).where(Workflow.status.in_(ACTIVE_STATUSES))
    return list(session.scalars(stmt))
