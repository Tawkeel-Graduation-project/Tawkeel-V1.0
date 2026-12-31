"""FastAPI application entry point."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from services.accounts.live import AccountDeletedError
from services.llm.exceptions import BudgetExceededError
from services.llm.factory import get_llm_provider
from services.llm.fallback import FallbackProvider, warn_if_unreachable
from services.rag.answer_cache import purge_legacy_answer_cache
from services.workflows.service import WorkflowNotFoundError

from app.account.router import router as account_router
from app.account.settings import router as account_settings_router
from app.admin.router import router as admin_router
from app.audit.router import router as audit_router
from app.auth.router import router as auth_router
from app.client.router import router as client_router
from app.core.client_ip import TrustedProxyMiddleware
from app.core.config import get_settings
from app.core.error_tracking import (
    ErrorReportingMiddleware,
    flush_errors,
    init_error_tracking,
)
from app.core.logging import configure_logging
from app.core.preflight import check_config, register_redaction
from app.core.versioning import (
    V1_PREFIX,
    UnversionedDeprecationMiddleware,
    api_path,
)
from app.core.warmup import start_warmup
from app.credits.router import router as credits_router
from app.db.session import dispose_probe_engine
from app.guest.router import router as guest_router
from app.health import keep_readiness_fresh
from app.health import router as health_router
from app.lawyer.router import router as lawyer_router
from app.legal.dependencies import require_consent
from app.legal.router import consents_router, legal_router
from app.llm.router import router as llm_router
from app.notifications.router import router as notifications_router
from app.retrieval.router import router as retrieval_router
from app.tools.router import router as tools_router

settings = get_settings()
configure_logging(settings.log_level)
init_error_tracking(settings)
register_redaction(settings)  # before the lifespan checks the LLM config


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    check_config(settings)
    provider = get_llm_provider(settings)
    if isinstance(provider, FallbackProvider):  # SCRUM-487: warn, never fail
        warn_if_unreachable(provider.fallback)
    # SCRUM-691: clear pre-v2 answer cache files containing raw question text
    # at startup, even when RAG_ANSWER_CACHE is disabled.
    purge_legacy_answer_cache(settings.rag_answer_cache_path)
    # Load the local models in the background so the first question is not
    # also waiting for them (SCRUM-462).
    start_warmup(settings)
    try:
        async with keep_readiness_fresh():
            yield
    finally:
        dispose_probe_engine()  # the check threads end by themselves
        flush_errors()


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
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Idempotency-Key",
        "X-Guest-Token",
    ],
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


# Around everything above, so no error is missed.
app.add_middleware(ErrorReportingMiddleware)
# Added last, so it runs first: everything after it sees the real client.
app.add_middleware(TrustedProxyMiddleware, hops=settings.trusted_proxy_hops)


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


@app.exception_handler(AccountDeletedError)
async def account_deleted_handler(_request: Request, _exc: AccountDeletedError):
    """The user deleted their data after this request signed in (SCRUM-560):
    the 401 their next request gets."""
    return JSONResponse(
        status_code=401,
        content={"detail": "Could not validate credentials"},
        headers={"WWW-Authenticate": "Bearer"},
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
            "/notifications",
            "/credits",
        )
    ):
        return await request_validation_exception_handler(request, exc)

    detail = [
        {key: error[key] for key in ("loc", "msg", "type") if key in error}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


@app.exception_handler(WorkflowNotFoundError)
async def intake_gone_handler(_request: Request, _exc: WorkflowNotFoundError):
    """Its client deleted their data after the route found it (SCRUM-560)."""
    return JSONResponse(status_code=404, content={"detail": "Intake not found"})


# Everything except /auth, /guest, /legal, /me/consents, /me/delete-data,
# GET /me/account, POST /me/password and /health* needs the current terms and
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
    # Not under /me: /me is exempt from the consent check (SCRUM-570).
    (notifications_router, "notifications"),
    (credits_router, "credits"),
):
    api.include_router(
        router, prefix=f"/{prefix}", tags=[prefix], dependencies=CONSENTED
    )

# The same routes twice (SCRUM-568): under /v1, and at the original paths, which
# are deprecated and left out of the API docs. /health and /health/ready stay
# unversioned.
app.include_router(api, prefix=V1_PREFIX)
app.include_router(api, include_in_schema=False)
app.include_router(health_router)


@app.get("/health")
def health_check() -> dict[str, str]:
    """Return a placeholder health response."""

    return {"status": "ok"}
