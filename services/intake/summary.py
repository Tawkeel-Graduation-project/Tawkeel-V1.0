"""Client review, edit and approval of the intake summary (SCRUM-342 / SCRUM-251).

The summary is the intake field set at ``workflow.state["intake"]["fields"]``.
The generated overview and cited articles live at
``workflow.state["intake"]["case_summary"]`` (SCRUM-338). The client may edit
the overview like a field (key ``"overview"``); cited articles are copied from
the chat and are not editable.

Phases (``services.workflows.intake.IntakePhase``):

- SUMMARY_REVIEW: the client may edit any field.
- APPROVED: a frozen snapshot is stored at ``workflow.state["summary"]`` and the
  workflow is ``completed``. Only this snapshot may ever reach a lawyer; read it
  with ``get_approved_summary``.

Nothing here commits: the caller commits once, so the state change, consent
row and audit events land together or not at all.
"""

import copy
import hashlib
import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import Workflow
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.availability.slots import SlotValidationError, WeeklySlot, check_slots
from services.intake.case_summary import OVERVIEW_MAX_CHARS
from services.intake.fields import (
    ALL_FIELDS,
    REQUIRED_FIELDS,
    SUMMARY_MAX_LENGTH,
    FieldStatus,
    IntakeField,
    Urgency,
)
from services.intake.niches import Niche
from services.intake.service import intake_state
from services.intake.validation import with_validation
from services.legal.consent import record_consent
from services.legal.registry import SHARE_SUMMARY
from services.workflows.intake import IntakePhase, can_advance_phase
from services.workflows.service import apply_transition, get_run
from services.workflows.states import WorkflowStatus

# The editable overview paragraph, sent alongside the 10 fields (SCRUM-338).
OVERVIEW_KEY = "overview"
# SCRUM-378: the client's preferred meeting times as weekly slots, next to the
# free-text ``preferred_times`` field (which stays as it is). Stored at
# ``state["intake"][PREFERRED_TIMES_KEY]`` as [{"weekday", "start", "end"}].
PREFERRED_TIMES_KEY = "preferred_times_structured"


class SummaryError(Exception):
    """Base class for summary review errors."""


class SummaryConflictError(SummaryError):
    """The summary can't be edited/approved in its current state (HTTP 409)."""


class SummaryValidationError(SummaryError):
    """An edited value is not acceptable (HTTP 422)."""


class SummaryNotApprovedError(SummaryError):
    """The intake has no approved summary; nothing may be sent to a lawyer."""


def _phase(run: Workflow) -> str | None:
    return (run.state or {}).get("phase")


def _normalize(field: str, raw: str | None) -> str | None:
    """The stored value for one edited field; None means "not provided"."""
    if field == OVERVIEW_KEY:
        value = (raw or "").strip()
        if len(value) > OVERVIEW_MAX_CHARS or "\x00" in value:
            raise SummaryValidationError("Invalid value for overview")
        return value or None
    try:
        f = IntakeField(field)
    except ValueError:
        raise SummaryValidationError(f"Unknown summary field: {field}") from None
    value = (raw or "").strip()
    if not value:
        return None
    if len(value) > SUMMARY_MAX_LENGTH[f] or "\x00" in value:
        raise SummaryValidationError(f"Invalid value for {f.value}")
    if f is IntakeField.NICHE and value not in {n.value for n in Niche}:
        raise SummaryValidationError("niche must be a key from the niche list")
    if f is IntakeField.URGENCY and value not in {u.value for u in Urgency}:
        raise SummaryValidationError("urgency must be urgent, soon or normal")
    return value


def _field_entry(value: str | None) -> dict[str, Any]:
    status = FieldStatus.PROVIDED if value is not None else FieldStatus.NOT_PROVIDED
    return {"status": status.value, "value": value}


def summary_values(fields: dict[str, Any]) -> dict[str, str | None]:
    """One value per field, None when not provided (as the client sees it)."""
    return {
        f.value: (
            fields[f.value]["value"]
            if fields[f.value]["status"] == FieldStatus.PROVIDED.value
            else None
        )
        for f in ALL_FIELDS
    }


_META_KEYS = {"overview", "evidence", "cited_articles", "client_edited"}


def case_summary(intake: dict[str, Any]) -> dict[str, Any]:
    """The generated summary metadata; empty for intakes from before SCRUM-338."""
    meta = intake.get("case_summary") or {}
    return {
        "overview": meta.get("overview"),
        "evidence": dict(meta.get("evidence") or {}),
        "cited_articles": list(meta.get("cited_articles") or []),
        "client_edited": list(meta.get("client_edited") or []),
        **{k: v for k, v in meta.items() if k not in _META_KEYS},
    }


def review_values(intake: dict[str, Any]) -> dict[str, str | None]:
    """Everything the client reviews and approves: the 10 fields + overview."""
    return {
        **summary_values(intake["fields"]),
        OVERVIEW_KEY: case_summary(intake)["overview"],
    }


def preferred_times_structured(intake: dict[str, Any]) -> list[dict[str, Any]]:
    """The structured preferred times, sorted; [] when none were given."""
    return list(intake.get(PREFERRED_TIMES_KEY) or [])


def _slot_dicts(slots: Sequence[WeeklySlot]) -> list[dict[str, Any]]:
    try:
        return [s.as_dict() for s in check_slots(slots)]
    except SlotValidationError as exc:
        raise SummaryValidationError(f"Invalid {PREFERRED_TIMES_KEY}: {exc}") from None


def update_summary(
    db: Session,
    run_id: uuid.UUID,
    edits: dict[str, str | None],
    *,
    actor_id: uuid.UUID,
    preferred_times: Sequence[WeeklySlot] | None = None,
) -> Workflow:
    """Save the client's edits; empty or None means "not provided".

    ``preferred_times``: the structured preferred times (SCRUM-378), replacing
    the stored ones; None leaves them unchanged, [] clears them.

    Raises:
        SummaryConflictError: not in SUMMARY_REVIEW (still in intake, or approved).
        SummaryValidationError: unknown field or invalid value. Nothing is saved.
    """
    run = get_run(db, run_id, lock=True, lock_actor_id=actor_id)
    if _phase(run) != IntakePhase.SUMMARY_REVIEW:
        raise SummaryConflictError("The summary can only be edited during review")
    values = {field: _normalize(field, raw) for field, raw in edits.items()}
    times = None if preferred_times is None else _slot_dicts(preferred_times)

    intake = intake_state(run)
    fields = copy.deepcopy(intake["fields"])
    meta = case_summary(intake)
    changed: list[str] = []
    for field, value in values.items():
        if field == OVERVIEW_KEY:
            if meta["overview"] != value:
                meta["overview"] = value
                changed.append(field)
            continue
        entry = _field_entry(value)
        if fields[field] != entry:
            fields[field] = entry
            changed.append(field)

    times_changed = times is not None and times != preferred_times_structured(intake)

    if changed or times_changed:
        # Evidence quoted the client's earlier words; an edited value is the
        # client's own statement now, so its old evidence no longer applies.
        for field in changed:
            meta["evidence"].pop(field, None)
        if changed:
            meta["client_edited"] = sorted({*meta["client_edited"], *changed})
        new_intake = {**intake, "fields": fields, "case_summary": meta}
        if times_changed:
            new_intake[PREFERRED_TIMES_KEY] = times
        # SCRUM-339: edited values are the client's own words, so their flags
        # go away; everything else is re-checked.
        context = ((run.state or {}).get("context") or {}).get("messages", [])
        updated = with_validation(new_intake, context)
        run.state = {**(run.state or {}), "intake": updated}
        # Field names only, never values: the client controls what is shared,
        # and text they removed must not survive in an audit timeline.
        log_event(
            db,
            actor_id=actor_id,
            action=AuditAction.SUMMARY_EDITED,
            workflow_id=run.id,
            after={
                "changed_fields": sorted(
                    [*changed, *([PREFERRED_TIMES_KEY] if times_changed else [])]
                )
            },
        )
    return run


def approve_summary(
    db: Session,
    run_id: uuid.UUID,
    submitted: dict[str, str | None],
    *,
    actor_id: uuid.UUID,
    share_summary_version: str | None = None,
    preferred_times: Sequence[WeeklySlot] | None = None,
) -> Workflow:
    """Approve exactly the stored summary and freeze it.

    ``submitted`` is what the client saw; a missing key counts as None. Records
    a ``share_summary`` consent for the current text (SCRUM-558), the approval
    audit event, and moves the workflow to ``completed`` with phase APPROVED.
    ``share_summary_version`` is the consent text the client saw; None means
    the current one (clients that don't send it). ``preferred_times`` is the
    structured preferred times the client saw (SCRUM-378); None counts as
    none, like a missing field key.

    Raises:
        SummaryConflictError: not in review, already approved, a required field
            is still missing, or ``submitted`` differs from the stored summary
            (including unknown keys or values that could never be stored).
        StaleVersionError: ``share_summary_version`` is not the current one.
    """
    run = get_run(db, run_id, lock=True, lock_actor_id=actor_id)
    phase = _phase(run)
    if phase == IntakePhase.APPROVED:
        raise SummaryConflictError("The summary is already approved")
    if not can_advance_phase(phase, IntakePhase.APPROVED):
        raise SummaryConflictError("The summary is not ready for approval")
    # Only compared, never stored, so anything that isn't the stored summary is
    # a mismatch (409), not a validation error.
    seen = {field: (raw or "").strip() or None for field, raw in submitted.items()}

    intake = intake_state(run)
    fields = intake["fields"]
    missing = [
        f.value
        for f in REQUIRED_FIELDS
        if fields[f.value]["status"] == FieldStatus.MISSING.value
    ]
    if missing:
        raise SummaryConflictError(
            f"Required fields are still missing: {', '.join(missing)}"
        )
    stored = review_values(intake)
    stored_times = preferred_times_structured(intake)
    seen_times = [s.as_dict() for s in sorted(preferred_times or [])]
    if (
        set(seen) - set(stored)
        or any(seen.get(field) != value for field, value in stored.items())
        or seen_times != stored_times
    ):
        raise SummaryConflictError("The summary changed; review it again")

    approved_at = datetime.now(UTC)
    consent = record_consent(
        db,
        actor_id,
        SHARE_SUMMARY,
        share_summary_version,
        accepted_at=approved_at.replace(tzinfo=None),  # column is naive UTC
    )

    meta = case_summary(intake)
    snapshot = {
        "fields": copy.deepcopy(fields),
        # SCRUM-338: what the lawyer reads first, and the articles the
        # assistant cited in the chat (copied, not generated).
        "overview": meta["overview"],
        "cited_articles": copy.deepcopy(meta["cited_articles"]),
        # SCRUM-378: weekly slots (Africa/Cairo local times), [] when none.
        PREFERRED_TIMES_KEY: copy.deepcopy(stored_times),
        "approved_at": approved_at.isoformat(),
        "approved_by": str(actor_id),
        "consent_id": str(consent.id),
    }
    apply_transition(
        db,
        run,
        WorkflowStatus.COMPLETED,
        state_patch={"phase": IntakePhase.APPROVED.value, "summary": snapshot},
        actor_id=actor_id,
    )
    digest = hashlib.sha256(
        json.dumps(
            {**stored, PREFERRED_TIMES_KEY: stored_times},
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    log_event(
        db,
        actor_id=actor_id,
        action=AuditAction.APPROVAL_APPROVED,
        workflow_id=run.id,
        after={
            "subject": "intake_summary",
            "approved_at": snapshot["approved_at"],
            "consent_id": snapshot["consent_id"],
            "summary_sha256": digest,
        },
    )
    return run


def get_approved_summary(workflow: Workflow) -> dict[str, Any]:
    """The frozen approved summary snapshot; the only thing a lawyer may receive.

    Returns a copy of ``{"fields", "overview", "cited_articles",
    "preferred_times_structured", "approved_at", "approved_by", "consent_id"}``
    (snapshots from before SCRUM-338 lack ``overview`` and ``cited_articles``,
    and from before SCRUM-378 ``preferred_times_structured``).

    Raises:
        SummaryNotApprovedError: the intake has not been approved.
    """
    state = workflow.state or {}
    summary = state.get("summary")
    if (
        state.get("phase") != IntakePhase.APPROVED
        or not isinstance(summary, dict)
        or not summary.get("approved_at")
    ):
        raise SummaryNotApprovedError("The summary has not been approved")
    return copy.deepcopy(summary)
