"""Admin: list lawyers and verify them (SCRUM-350), so a new lawyer can be
shown to clients without editing the database."""

import pathlib
import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status
from services.eval.results import RUN_ID, EvalRun, EvalRunSummary, get_run, list_runs
from services.lawyers.profile import (
    ADMIN_LIST_DEFAULT_LIMIT,
    ADMIN_LIST_MAX_LIMIT,
    IncompleteProfileError,
    ProfileNotFoundError,
    list_profiles,
    set_verified,
)
from services.llm.report import ReportRangeError, daily_usage, month_status
from services.llm.usage import get_meter, micros_to_usd
from services.security.verification_storage import (
    EncryptedVerificationStore,
    VerificationDocKind,
)
from sqlalchemy.orm import Session

from app.admin.schemas import (
    AdminLawyerResponse,
    BudgetAlertResponse,
    DailyUsageResponse,
    UsageDay,
    UsageStatusResponse,
    UsageTotals,
)
from app.auth.dependencies import require_admin
from app.core.config import get_settings
from app.db.models import LawyerProfile, User
from app.db.session import get_db

router = APIRouter(dependencies=[Depends(require_admin)])


def _response(profile: LawyerProfile, user: User) -> AdminLawyerResponse:
    return AdminLawyerResponse.of(
        profile, user, email=user.email, created_at=user.created_at
    )


@router.get("/lawyers", response_model=list[AdminLawyerResponse])
def list_lawyers(
    verified: bool | None = None,
    limit: int = Query(default=ADMIN_LIST_DEFAULT_LIMIT, ge=1, le=ADMIN_LIST_MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> list[AdminLawyerResponse]:
    """Lawyers, newest registration first; ``verified`` filters (omit for all)."""
    rows = list_profiles(db, verified=verified, limit=limit, offset=offset)
    return [_response(profile, user) for profile, user in rows]


def _set_verified(
    db: Session, profile_id: uuid.UUID, verified: bool, admin: User
) -> AdminLawyerResponse:
    try:
        profile, user = set_verified(db, profile_id, verified, actor_id=admin.id)
    except ProfileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except IncompleteProfileError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    db.commit()
    return _response(profile, user)


@router.post("/lawyers/{profile_id}/verify", response_model=AdminLawyerResponse)
def verify_lawyer(
    profile_id: uuid.UUID,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AdminLawyerResponse:
    """Show the lawyer to clients. 409 if full_name, niches or city is missing;
    already verified: 200, nothing written."""
    return _set_verified(db, profile_id, True, admin)


@router.post("/lawyers/{profile_id}/unverify", response_model=AdminLawyerResponse)
def unverify_lawyer(
    profile_id: uuid.UUID,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AdminLawyerResponse:
    """Hide the lawyer from clients and block new requests. Existing requests
    and cases are unchanged."""
    return _set_verified(db, profile_id, False, admin)


@router.get("/lawyers/{profile_id}/verification-docs/{doc_kind}")
def get_verification_document(
    profile_id: uuid.UUID,
    doc_kind: VerificationDocKind,
    _admin: User = Depends(require_admin),
) -> Response:
    """Admin-only decrypted access to verification ID/selfie before decision."""
    store = EncryptedVerificationStore()
    try:
        content = store.load(profile_id, doc_kind)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Verification document not found",
        ) from exc
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


# --- LLM usage (SCRUM-484) ------------------------------------------------------
# Days and months are Africa/Cairo calendar periods; money is a decimal string
# in USD with 6 places ("1.234567").


def _totals(part: dict[str, Any]) -> dict[str, Any]:
    return {
        "calls": part["calls"],
        "prompt_tokens": part["prompt_tokens"],
        "completion_tokens": part["completion_tokens"],
        "total_tokens": part["total_tokens"],
        "cost_usd": micros_to_usd(part["cost_usd_micros"]),
        "estimated_calls": part["estimated_calls"],
    }


@router.get("/usage/daily", response_model=DailyUsageResponse)
def usage_daily(
    from_: date = Query(alias="from"),
    to: date = Query(),
    db: Session = Depends(get_db),
) -> DailyUsageResponse:
    """Per Cairo day from ``from`` to ``to`` (inclusive, at most 92 days):
    calls, tokens and cost, also split by purpose. Days without calls are
    included with zeros."""
    try:
        days = daily_usage(db, from_, to)
    except ReportRangeError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    return DailyUsageResponse(
        timezone="Africa/Cairo",
        from_=from_,
        to=to,
        days=[
            UsageDay(
                date=day["date"],
                **_totals(day),
                by_purpose={
                    purpose: UsageTotals(**_totals(part))
                    for purpose, part in day["by_purpose"].items()
                },
            )
            for day in days
        ],
    )


@router.get("/usage/status", response_model=UsageStatusResponse)
def usage_status(db: Session = Depends(get_db)) -> UsageStatusResponse:
    """This Cairo month's spend against ``LLM_MONTHLY_BUDGET_USD`` and the
    80% / 100% alerts already sent."""
    info = month_status(db, get_meter())
    return UsageStatusResponse(
        month=info["month"],
        timezone="Africa/Cairo",
        spend_usd=micros_to_usd(info["spend_micros"]),
        budget_usd=micros_to_usd(info["budget_micros"]),
        percent=info["percent"],
        alerts_fired=[
            BudgetAlertResponse(
                threshold=a.threshold,
                spend_usd=micros_to_usd(a.spend_usd_micros),
                budget_usd=micros_to_usd(a.budget_usd_micros),
                fired_at=a.fired_at,
            )
            for a in info["alerts"]
        ],
        user_daily_token_limit=info["user_daily_token_limit"],
    )


# --- Evaluation runs (SCRUM-439 history, SCRUM-438 results) ---------------------
# Read-only: the metrics of the runs the eval scripts saved. Prompts, attack
# texts and per-case outputs are never returned.


def get_eval_results_dir() -> pathlib.Path:
    return get_settings().eval_results_dir


@router.get("/eval/runs", response_model=list[EvalRunSummary])
def eval_runs(
    results_dir: pathlib.Path = Depends(get_eval_results_dir),
) -> list[EvalRun]:
    """Every saved run, newest first. Empty when nothing has been saved.
    ``response_model`` keeps only the summary fields."""
    return list_runs(results_dir)


@router.get("/eval/runs/{run_id}", response_model=EvalRun)
def eval_run(
    run_id: str = Path(max_length=64, pattern=RUN_ID.pattern),
    results_dir: pathlib.Path = Depends(get_eval_results_dir),
) -> EvalRun:
    """One run with its metrics; 404 if there is no such run."""
    run = get_run(results_dir, run_id)
    if run is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail="Evaluation run not found"
        )
    return run
