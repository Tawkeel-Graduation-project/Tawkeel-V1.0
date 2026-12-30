"""Load an intake's approved summary and the verified lawyers, then match (SCRUM-352).

Only the approved snapshot is read (the client checked it), and only two of
its fields: the niche and the budget. Lawyers who already declined this intake
are left out, because the send step would refuse them anyway; so are lawyers who
let it expire (SCRUM-575), though the client may still send to them directly, and
invented (``.test``) lawyers for a real client, and the reverse (SCRUM-443).
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.db.models import LawyerProfile, User, Workflow
from services.availability.service import (
    upcoming_blocks_by_lawyer,
    weekly_slots_by_lawyer,
)
from services.intake.fields import FieldStatus, IntakeField
from services.intake.summary import get_approved_summary
from services.matching.budget import parse_budget
from services.matching.rules import Candidate, Criteria, MatchResult, match_lawyers
from services.requests.send import intake_requests, list_verified_lawyers
from services.requests.states import RequestStatus


@dataclass(frozen=True)
class IntakeMatches:
    criteria: Criteria
    result: MatchResult
    profiles: dict[uuid.UUID, tuple[LawyerProfile, User]]


def _provided(fields: dict, key: IntakeField) -> str | None:
    field = fields.get(key.value) or {}
    value = field.get("value")
    if field.get("status") != FieldStatus.PROVIDED.value or not isinstance(value, str):
        return None
    return value


def match_intake(
    db: Session, run: Workflow, *, client_id: uuid.UUID, now: datetime
) -> IntakeMatches:
    """``client_id`` is the signed-in client; the caller has checked that the
    intake is theirs. Raises SummaryNotApprovedError if it is not approved."""
    fields = get_approved_summary(run)["fields"]
    criteria = Criteria(
        niche=_provided(fields, IntakeField.NICHE),
        budget_max=parse_budget(_provided(fields, IntakeField.BUDGET)),
    )
    left_out = {  # a decline by the system doesn't count (SCRUM-550)
        r.lawyer_id
        for r in intake_requests(db, run.id)
        if r.status == RequestStatus.EXPIRED
        or (r.status == RequestStatus.DECLINED and not r.declined_by_system)
    }
    lawyers = [
        (p, u) for p, u in list_verified_lawyers(db, client_id) if p.id not in left_out
    ]
    ids = [p.id for p, _ in lawyers]
    slots = weekly_slots_by_lawyer(db, ids)
    blocks = upcoming_blocks_by_lawyer(db, ids, now)
    candidates = [
        Candidate(
            id=p.id,
            niches=tuple(p.niches or ()),
            fee_min=p.fee_min,
            fee_max=p.fee_max,
            years_experience=p.years_experience,
            city=p.city,
            rating=float(p.rating) if p.rating is not None else None,
            slots=tuple(slots.get(p.id, ())),
            blocks=tuple(blocks.get(p.id, ())),
        )
        for p, _ in lawyers
    ]
    return IntakeMatches(
        criteria=criteria,
        result=match_lawyers(candidates, criteria, now=now),
        profiles={p.id: (p, u) for p, u in lawyers},
    )
