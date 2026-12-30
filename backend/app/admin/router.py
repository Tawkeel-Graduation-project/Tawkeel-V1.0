"""Admin: list lawyers and verify them (SCRUM-350), so a new lawyer can be
shown to clients without editing the database; review uploaded verification
documents in a queue (SCRUM-548)."""

import logging
import pathlib
import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status
from services.accounts.live import AccountDeletedError
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.credits.service import grant_credits
from services.eval.results import RUN_ID, EvalRun, EvalRunSummary, get_run, list_runs
from services.lawyers.profile import (
    ADMIN_LIST_DEFAULT_LIMIT,
    ADMIN_LIST_MAX_LIMIT,
    IncompleteProfileError,
    ProfileNotFoundError,
    SelfReviewError,
    list_profiles,
    set_verified,
)
from services.lawyers.verification import (
    VerificationConflictError,
    approve,
    pending_queue,
    record_doc_view,
    reject,
)
from services.llm.report import ReportRangeError, daily_usage, month_status
from services.llm.usage import get_meter, micros_to_usd
from services.security.verification_storage import (
    EncryptedVerificationStore,
    VerificationDocKind,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.account.router import get_verification_store
from app.admin.schemas import (
    AdminLawyerResponse,
    BudgetAlertResponse,
    DailyUsageResponse,
    GrantCreditsRequest,
    GrantCreditsResponse,
    RejectVerificationRequest,
    UsageDay,
    UsageStatusResponse,
    UsageTotals,
    VerificationQueueItem,
)
from app.auth.dependencies import require_admin
from app.core.config import get_settings
from app.core.readiness import ReadinessDetails
from app.credits.charging import idempotency_key
from app.db.models import LawyerProfile, User
from app.db.session import get_db
from app.health import readiness_result
from app.lawyer.schemas import VerificationDocuments

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_admin)])


@router.get(
    "/health/ready",
    response_model=ReadinessDetails,
    responses={503: {"model": ReadinessDetails}},
)
async def readiness_details(
    result: ReadinessDetails = Depends(readiness_result),
) -> ReadinessDetails:
    """Run the readiness checks and show each part (SCRUM-444); a result up to 30
    seconds old is reused. A timer runs them too, for ``GET /health/ready``."""
    return result


def _response(profile: LawyerProfile, user: User) -> AdminLawyerResponse:
    return AdminLawyerResponse.of(
        profile,
        user,
        email=user.email,
        created_at=user.created_at,
        verification_status=profile.verification_status,
        submitted_at=profile.submitted_at,
        decided_at=profile.decided_at,
        rejection_reason_code=profile.rejection_reason_code,
    )


def _self_review(exc: SelfReviewError) -> HTTPException:
    return HTTPException(
        status.HTTP_403_FORBIDDEN, detail={"code": "self_review", "message": str(exc)}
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


def _purge_after_commit(
    store: EncryptedVerificationStore, profile_id: uuid.UUID
) -> None:
    """After a decision is committed, the images go (SCRUM-556). On a rollback
    this never runs, so nothing is lost; if it fails, the purge job retries."""
    try:
        store.purge_profile(profile_id)
    except OSError:
        logger.exception("Verification images not purged; the purge job will retry")


def _set_verified(
    db: Session,
    profile_id: uuid.UUID,
    verified: bool,
    admin: User,
    store: EncryptedVerificationStore,
) -> AdminLawyerResponse:
    was = db.scalar(
        select(LawyerProfile.verified).where(LawyerProfile.id == profile_id)
    )
    try:
        profile, user = set_verified(db, profile_id, verified, actor_id=admin.id)
    except ProfileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except IncompleteProfileError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SelfReviewError as exc:
        raise _self_review(exc) from exc
    db.commit()
    if was is not None and was != verified:  # a no-op never touches uploads
        _purge_after_commit(store, profile.id)
    return _response(profile, user)


@router.post("/lawyers/{profile_id}/verify", response_model=AdminLawyerResponse)
def verify_lawyer(
    profile_id: uuid.UUID,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    store: EncryptedVerificationStore = Depends(get_verification_store),
) -> AdminLawyerResponse:
    """Show the lawyer to clients. 409 if full_name, niches or city is missing;
    already verified: 200, nothing written. Images are purged after the commit."""
    return _set_verified(db, profile_id, True, admin, store)


@router.post("/lawyers/{profile_id}/unverify", response_model=AdminLawyerResponse)
def unverify_lawyer(
    profile_id: uuid.UUID,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    store: EncryptedVerificationStore = Depends(get_verification_store),
) -> AdminLawyerResponse:
    """Hide the lawyer from clients and block new requests. Existing requests
    and cases are unchanged. Any image left is purged after the commit."""
    return _set_verified(db, profile_id, False, admin, store)


@router.get("/lawyers/{profile_id}/verification-docs/{doc_kind}")
def get_verification_document(
    profile_id: uuid.UUID,
    doc_kind: VerificationDocKind,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    store: EncryptedVerificationStore = Depends(get_verification_store),
) -> Response:
    """One decrypted image. 404 if the profile or the image doesn't exist.
    Every view is written to the audit log (``verification.doc_viewed``)."""
    if db.get(LawyerProfile, profile_id) is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail="Lawyer profile not found"
        )
    try:
        content = store.load(profile_id, doc_kind)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Verification document not found",
        ) from exc
    record_doc_view(db, admin_id=admin.id, profile_id=profile_id, kind=doc_kind)
    db.commit()  # logged before a byte is sent
    return Response(
        content=content,
        media_type=_media_type(content),
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="verification-doc"',
        },
    )


def _media_type(content: bytes) -> str:
    for prefix, media_type in (
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"%PDF-", "application/pdf"),
    ):
        if content.startswith(prefix):
            return media_type
    return "application/octet-stream"


# --- verification queue (SCRUM-548) -------------------------------------------


@router.get("/verification/queue", response_model=list[VerificationQueueItem])
def verification_queue(
    limit: int = Query(default=ADMIN_LIST_DEFAULT_LIMIT, ge=1, le=ADMIN_LIST_MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    store: EncryptedVerificationStore = Depends(get_verification_store),
) -> list[VerificationQueueItem]:
    """Lawyers waiting for review, oldest submission first."""
    return [
        VerificationQueueItem(
            profile_id=profile.id,
            full_name=user.full_name,
            email=user.email,
            bar_card_number=profile.bar_card_number,
            city=profile.city,
            niches=profile.niches or [],
            submitted_at=profile.submitted_at,
            documents=VerificationDocuments(**store.present(profile.id)),
        )
        for profile, user in pending_queue(db, limit=limit, offset=offset)
    ]


def _decide(db: Session, decide) -> AdminLawyerResponse:
    try:
        profile, user = decide()
    except ProfileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SelfReviewError as exc:
        raise _self_review(exc) from exc
    except VerificationConflictError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "not_pending", "status": exc.status},
        ) from exc
    except IncompleteProfileError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    db.commit()
    return _response(profile, user)


@router.post(
    "/lawyers/{profile_id}/verification/approve", response_model=AdminLawyerResponse
)
def approve_verification(
    profile_id: uuid.UUID,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    store: EncryptedVerificationStore = Depends(get_verification_store),
) -> AdminLawyerResponse:
    """pending -> approved: the lawyer is verified and shown to clients. The
    images are purged after the commit."""
    response = _decide(db, lambda: approve(db, profile_id, admin_id=admin.id))
    _purge_after_commit(store, profile_id)
    return response


@router.post(
    "/lawyers/{profile_id}/verification/reject", response_model=AdminLawyerResponse
)
def reject_verification(
    profile_id: uuid.UUID,
    payload: RejectVerificationRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AdminLawyerResponse:
    """pending -> rejected, with a reason (and note) the lawyer sees. They can
    upload again and resubmit."""
    return _decide(
        db,
        lambda: reject(
            db,
            profile_id,
            admin_id=admin.id,
            reason_code=payload.reason_code,
            note=payload.note,
        ),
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


# --- credits (SCRUM-542) --------------------------------------------------------


@router.post("/credits/grant", response_model=GrantCreditsResponse)
def grant_user_credits(
    payload: GrantCreditsRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    key: str = Depends(idempotency_key),
) -> GrantCreditsResponse:
    """Give a client extra free questions, on top of this month's allowance.
    404 unknown or deleted user; 409 ``unlimited_role`` for a lawyer or an
    admin. The same ``Idempotency-Key`` again grants nothing more."""
    user = db.get(User, payload.user_id)
    if user is None or user.deleted_at is not None or user.role == "system":
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="User not found")
    if user.role != "client":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "unlimited_role",
                "message": "Lawyers and admins have unlimited questions",
            },
        )
    try:
        balance, replayed = grant_credits(
            db, user.id, payload.amount, idempotency_key=key, note=payload.note
        )
    except AccountDeletedError as exc:  # since the check above
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="User not found") from exc
    if not replayed:
        log_event(
            db,
            actor_id=admin.id,
            action=AuditAction.CREDITS_GRANTED,
            after={"user_id": str(user.id), "amount": payload.amount},
        )
    db.commit()
    return GrantCreditsResponse(
        user_id=user.id, granted=payload.amount, balance=balance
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
