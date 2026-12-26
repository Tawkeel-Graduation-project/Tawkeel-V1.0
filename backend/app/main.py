"""FastAPI application entry point."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from services.llm.exceptions import BudgetExceededError
from services.llm.factory import get_llm_provider
from services.llm.outbound import get_outbound_filter, register_outbound_filter
from services.llm.redaction.crypto import require_redaction_keys
from services.llm.redaction.outbound_filter import (
    AuditingOutboundFilter,
    build_default_outbound_filter,
)
from services.llm.usage import configure_meter, get_meter
from services.security.verification_storage import require_verification_key

from app.account.router import router as account_router
from app.account.settings import router as account_settings_router
from app.admin.router import router as admin_router
from app.audit.router import router as audit_router
from app.auth.router import router as auth_router
from app.client.router import get_chat_embedder, get_chat_provider
from app.client.router import router as client_router
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.versioning import (
    V1_PREFIX,
    UnversionedDeprecationMiddleware,
    api_path,
)
from app.core.readiness import Probes, Readiness, ReadinessResponse
from app.core.warmup import start_warmup
from app.db.session import probe_session
from app.guest.router import router as guest_router
from app.lawyer.router import router as lawyer_router
from app.legal.dependencies import require_consent
from app.legal.router import consents_router, legal_router
from app.llm.metering import build_meter
from app.llm.router import router as llm_router
from app.retrieval.router import router as retrieval_router
from app.tools.router import router as tools_router

settings = get_settings()
configure_logging(settings.log_level)
# Register the outbound PII redaction filter at startup before lifespan checks
# LLM config so provider=openai starts cleanly and never sends raw text (SCRUM-483).
if not settings.llm_allow_unredacted:
    register_outbound_filter(build_default_outbound_filter())


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    # Fail now, not at the first upload or AI call: verification storage and
    # online-provider redaction / pricing secrets must be present at boot.
    require_verification_key(settings)
    if settings.llm_allow_unredacted and isinstance(
        get_outbound_filter(), AuditingOutboundFilter
    ):
        register_outbound_filter(None)
    if (
        settings.llm_provider == "openai"
        and not settings.llm_allow_unredacted
        and isinstance(get_outbound_filter(), AuditingOutboundFilter)
    ):
        require_redaction_keys(settings)
    provider = get_llm_provider(settings)
    configure_meter(build_meter(settings))
    get_meter().require_configured(provider.name, provider.model_name)
    # Load the local models in the background so the first question is not
    # also waiting for them (SCRUM-462).
    start_warmup(settings)
    yield


app = FastAPI(title="Tawkeel Backend", lifespan=lifespan)

# Added first, so it is the innermost: see the class (SCRUM-568).
app.add_middleware(
    UnversionedDeprecationMiddleware, sunset=settings.api_unversioned_sunset
)

# The frontend runs on another origin (localhost:3000), so the browser needs
# CORS to call the API. Auth is a Bearer header, never cookies.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    """Attach baseline HTTP security headers to every response (SCRUM-520)."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    response.headers.setdefault(
        "Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"
    )
    if settings.app_env.strip().lower() == "production":
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


@app.exception_handler(BudgetExceededError)
async def budget_exceeded_handler(_request: Request, exc: BudgetExceededError):
    """SCRUM-484: 503 ``budget_exceeded`` (the team's month is used up) or 429
    ``user_limit_reached`` (this user's day), with a short Arabic message."""
    headers = {}
    if exc.retry_after_seconds:
        headers["Retry-After"] = str(exc.retry_after_seconds)
    return JSONResponse(
        status_code=exc.http_status,
        content={
            "detail": {
                "code": exc.code,
                "message_ar": exc.message_ar,
                "retryable": exc.retryable,
            }
        },
        headers=headers,
    )


@app.exception_handler(RequestValidationError)
async def sensitive_validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Redact submitted values from client, lawyer, auth, and retrieval errors."""
    if not api_path(request.scope).startswith(
        (
            "/audit",  # GET /audit itself has no trailing slash
            "/auth/",
            "/retrieval/",
            "/client/",
            "/lawyer/",
            "/tools/",
            "/llm/",
            "/admin/",
            "/me/",
            "/guest/",
        )
    ):
        return await request_validation_exception_handler(request, exc)

    detail = [
        {key: error[key] for key in ("loc", "msg", "type") if key in error}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


# Everything except /auth, /guest, /legal, /me/consents, /me/delete-data,
# GET /me/account, POST /me/password and /health needs the current terms and
# privacy consents (SCRUM-558).
CONSENTED = [Depends(require_consent)]
api = APIRouter()
api.include_router(auth_router, prefix="/auth", tags=["auth"])
api.include_router(guest_router, prefix="/guest", tags=["guest"])
api.include_router(legal_router, prefix="/legal", tags=["legal"])
api.include_router(consents_router, prefix="/me", tags=["legal"])
# No consent needed to delete your data (SCRUM-560).
api.include_router(account_router, prefix="/me", tags=["account"])
# Account settings (SCRUM-565): PATCH /me/account checks consent itself.
api.include_router(account_settings_router, prefix="/me", tags=["account"])
for router, prefix in (
    (audit_router, "audit"),
    (retrieval_router, "retrieval"),
    (client_router, "client"),
    (lawyer_router, "lawyer"),
    (tools_router, "tools"),
    (llm_router, "llm"),
    (admin_router, "admin"),
):
    api.include_router(
        router, prefix=f"/{prefix}", tags=[prefix], dependencies=CONSENTED
    )

# The same routes twice (SCRUM-568): under /v1, and at the original paths, which
# are deprecated and left out of the API docs. /health stays unversioned.
app.include_router(api, prefix=V1_PREFIX)
app.include_router(api, include_in_schema=False)


@app.get("/health")
def health_check() -> dict[str, str]:
    """Return a placeholder health response."""

    return {"status": "ok"}


def get_readiness_probes() -> Probes:
    """The chat's own embedder and model, with short timeouts and no retries, so
    a dead one can't keep worker threads busy. Built inside the check, which
    reports an error as failed (overridable in tests)."""
    quick = settings.model_copy(
        update={
            "llm_timeout_seconds": 5.0,
            "openai_timeout_seconds": 5.0,
            "openai_total_deadline_seconds": 5.0,
            "llm_max_attempts": 1,
        }
    )
    return lambda: get_chat_embedder(quick), lambda: get_chat_provider(quick)


readiness = Readiness()


@app.get(
    "/health/ready",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse}},
)
async def readiness_check(
    response: Response,
    probes: Probes = Depends(get_readiness_probes),
) -> ReadinessResponse:
    """200 when the assistant can answer, 503 with the failed parts when not."""
    result = await readiness.check(probe_session, *probes)
    if result.status != "ready":
        response.status_code = 503
    return result
