"""Persist intake turns on the workflow run (SCRUM-334).

The intake lives at ``workflow.state["intake"]`` next to the chat snapshot in
``workflow.state["context"]``, so later steps (summary, approval) read one place.
The LLM call happens without holding a row lock; the result is written only if
no other turn was saved meanwhile (optimistic check), else ``IntakeConflictError``.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import Workflow
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.intake.agent import (
    ABANDON_AFTER,
    MAX_AGENT_QUESTIONS,
    TurnOutcome,
    close_abandoned,
    last_activity_at,
    new_intake_state,
    run_turn,
)
from services.llm.provider import BaseLLMProvider
from services.workflows.intake import IntakePhase
from services.workflows.service import apply_transition, get_run
from services.workflows.states import WorkflowKind, WorkflowStatus


class IntakeTurnError(Exception):
    """The turn can't be taken in the intake's current state (HTTP 409)."""


class IntakeConflictError(IntakeTurnError):
    """Another turn was saved while this one was being processed."""


def intake_state(run: Workflow) -> dict[str, Any]:
    """The run's intake state, or a fresh one if intake hasn't opened yet."""
    return (run.state or {}).get("intake") or new_intake_state()


def _client_chat_messages(run: Workflow) -> list[str]:
    """The client's own messages from the carried-over chat (never the answers)."""
    context = (run.state or {}).get("context") or {}
    return [
        m.get("content", "")
        for m in context.get("messages", [])
        if m.get("role") == "user"
    ]


def _ensure_open(run: Workflow) -> None:
    state = run.state or {}
    if (
        run.kind != WorkflowKind.INTAKE.value
        or run.status != WorkflowStatus.RUNNING.value
        or state.get("phase") != IntakePhase.INTAKE.value
    ):
        raise IntakeTurnError("Intake is not in progress")
    if intake_state(run).get("complete"):
        raise IntakeTurnError("Intake is already complete")


async def take_turn(
    session: Session,
    provider: BaseLLMProvider,
    run_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    client_message: str | None,
    max_questions: int = MAX_AGENT_QUESTIONS,
) -> tuple[Workflow, TurnOutcome]:
    """Open the intake (``client_message=None``) or answer the agent's question."""
    run = get_run(session, run_id)
    _ensure_open(run)
    current = intake_state(run)
    seen_turns = len(current["turns"])
    if client_message is None and seen_turns:
        raise IntakeTurnError("Intake has already started")
    if client_message is not None and not seen_turns:
        raise IntakeTurnError("Intake has not started yet")
    opening_context = _client_chat_messages(run)
    session.rollback()  # end the read transaction before the slow model call

    outcome = await run_turn(
        provider,
        current,
        client_message,
        opening_context=opening_context,
        max_questions=max_questions,
    )

    run = get_run(session, run_id, lock=True)
    try:
        _ensure_open(run)
        if len(intake_state(run)["turns"]) != seen_turns:
            raise IntakeConflictError("Another answer was saved first; reload")
    except IntakeTurnError:
        session.rollback()
        raise

    run.state = {**(run.state or {}), "intake": outcome.state}
    log_event(
        session,
        actor_id=actor_id,
        action=AuditAction.AI_PROPOSAL_GENERATED,
        workflow_id=run.id,
        after={
            "kind": "intake_turn",
            "turn": outcome.state["agent_questions"],
            "source": outcome.source,
            "model_ok": outcome.model_ok,
            "target_field": outcome.target_field,
            "changed_fields": outcome.changed_fields,
            "overrides": outcome.overrides,
            "complete": outcome.complete,
            "exit_reason": outcome.exit_reason,
        },
    )
    if outcome.complete:
        # Intake ended (all fields answered, client finished, or question cap;
        # SCRUM-336): open summary review (SCRUM-342) in the same commit.
        apply_transition(
            session,
            run,
            WorkflowStatus.AWAITING_APPROVAL,
            state_patch={"phase": IntakePhase.SUMMARY_REVIEW.value},
            actor_id=actor_id,
        )
    session.commit()
    session.refresh(run)
    return run, outcome


# --- abandonment (SCRUM-337) -------------------------------------------------


def _last_activity(run: Workflow) -> datetime | None:
    """Last turn, or else the last status change (e.g. intake opened)."""
    at = last_activity_at(intake_state(run))
    if at is not None:
        return at
    for entry in reversed((run.state or {}).get("history", [])):
        try:
            parsed = datetime.fromisoformat(entry["at"])
        except (KeyError, TypeError, ValueError):
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def is_abandoned(
    run: Workflow, *, after: timedelta = ABANDON_AFTER, now: datetime | None = None
) -> bool:
    """True if this intake is still collecting answers but idle for ``after``.

    An intake whose activity time is unknown is never treated as abandoned.
    """
    state = run.state or {}
    if (
        run.kind != WorkflowKind.INTAKE.value
        or run.status != WorkflowStatus.RUNNING.value
        or state.get("phase") != IntakePhase.INTAKE.value
        or intake_state(run).get("complete")
    ):
        return False
    last = _last_activity(run)
    return last is not None and (now or datetime.now(UTC)) - last >= after


def close_if_abandoned(
    session: Session,
    run: Workflow,
    *,
    actor_id: uuid.UUID,
    after: timedelta = ABANDON_AFTER,
    now: datetime | None = None,
) -> Workflow:
    """Close ``run`` if the client abandoned it; otherwise return it unchanged.

    Checked whenever an intake is touched (opened, answered, or restarted from
    the chat), so no background job is needed. With the facts known the
    intake moves to summary review like a normal finish; without them it is
    marked failed and a new intake can be started from the same chat.
    ``actor_id`` is the client whose action triggered the check.
    """
    if not is_abandoned(run, after=after, now=now):
        return run
    run = get_run(session, run.id, lock=True)
    if not is_abandoned(run, after=after, now=now):  # someone answered meanwhile
        session.rollback()
        return run

    idle_since = _last_activity(run)
    new_intake, usable = close_abandoned(intake_state(run))
    run.state = {**(run.state or {}), "intake": new_intake}
    log_event(
        session,
        actor_id=actor_id,
        action=AuditAction.INTAKE_ABANDONED,
        workflow_id=run.id,
        after={
            "kind": "intake_abandoned",
            "idle_since": idle_since.isoformat() if idle_since else None,
            "after_hours": after.total_seconds() / 3600,
            "usable": usable,
            "agent_questions": new_intake.get("agent_questions", 0),
            "exit_reason": new_intake["exit_reason"],
        },
    )
    if usable:
        apply_transition(
            session,
            run,
            WorkflowStatus.AWAITING_APPROVAL,
            state_patch={"phase": IntakePhase.SUMMARY_REVIEW.value},
            actor_id=actor_id,
        )
    else:
        apply_transition(session, run, WorkflowStatus.FAILED, actor_id=actor_id)
    session.commit()
    session.refresh(run)
    return run
