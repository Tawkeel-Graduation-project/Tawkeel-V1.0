"""FastAPI application entry point."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from services.llm.factory import get_llm_provider

from app.admin.router import router as admin_router
from app.audit.router import router as audit_router
from app.auth.router import router as auth_router
from app.client.router import router as client_router
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.warmup import start_warmup
from app.lawyer.router import router as lawyer_router
from app.llm.router import router as llm_router
from app.retrieval.router import router as retrieval_router
from app.tools.router import router as tools_router

settings = get_settings()
configure_logging(settings.log_level)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    # Fail now, not at the first question: a missing OPENAI_API_KEY or no
    # redaction filter for an online provider is a configuration error.
    get_llm_provider(settings)
    # Load the local models in the background so the first question is not
    # also waiting for them (SCRUM-462).
    start_warmup(settings)
    yield


app = FastAPI(title="Tawkeel Backend", lifespan=lifespan)

# The frontend runs on another origin (localhost:3000), so the browser needs
# CORS to call the API. Auth is a Bearer header, never cookies.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.exception_handler(RequestValidationError)
async def sensitive_validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Redact submitted values from client, lawyer, auth, and retrieval errors."""
    if not request.url.path.startswith(
        (
            "/audit/",
            "/auth/",
            "/retrieval/",
            "/client/",
            "/lawyer/",
            "/tools/",
            "/llm/",
            "/admin/",
        )
    ):
        return await request_validation_exception_handler(request, exc)

    detail = [
        {key: error[key] for key in ("loc", "msg", "type") if key in error}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


app.include_router(audit_router, prefix="/audit", tags=["audit"])
app.include_router(auth_router, prefix="/auth", tags=["auth"])
app.include_router(retrieval_router, prefix="/retrieval", tags=["retrieval"])
app.include_router(client_router, prefix="/client", tags=["client"])
app.include_router(lawyer_router, prefix="/lawyer", tags=["lawyer"])
app.include_router(tools_router, prefix="/tools", tags=["tools"])
app.include_router(llm_router, prefix="/llm", tags=["llm"])
app.include_router(admin_router, prefix="/admin", tags=["admin"])


@app.get("/health")
def health_check() -> dict[str, str]:
    """Return a placeholder health response."""

    return {"status": "ok"}
