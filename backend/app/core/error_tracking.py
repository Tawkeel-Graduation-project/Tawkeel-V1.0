"""Report unexpected errors to Sentry or GlitchTip, without personal data
(SCRUM-601). See docs/monitoring.md.

Off unless SENTRY_DSN is set. The SDK's integrations are all off: they patch
libraries to collect requests, queries, prompts and log lines. Errors are
reported only from the places that call ``report_error`` here, and ``_filter``
builds each event again from an allowlist, so new SDK fields are never sent.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import PurePath
from typing import Any

import sentry_sdk
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings

logger = logging.getLogger(__name__)

FLUSH_SECONDS = 5
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_FRAME_KEYS = ("filename", "function", "module", "lineno")

# SDK 3 collects all of this unless told not to.
_COLLECT_NOTHING = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {"request": {"mode": "off"}},
    "http_bodies": [],
    "url_query_params": {"mode": "off"},
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
    "frame_context_lines": 0,
}

# The request being served: {"scope", "status"}. None in scripts.
_request: ContextVar[dict[str, Any] | None] = ContextVar(
    "tracked_request", default=None
)


def init_error_tracking(settings: Settings) -> None:
    """Turn tracking on if SENTRY_DSN is set; otherwise do nothing at all.
    A malformed DSN stops the start, like any other bad setting."""
    dsn = settings.sentry_dsn.get_secret_value().strip() if settings.sentry_dsn else ""
    if not dsn:
        return
    sentry_sdk.init(
        dsn=dsn,
        environment=settings.sentry_environment or settings.app_env,
        # Never None: the SDK would guess the release and read the host's name.
        release=settings.sentry_release or "",
        server_name="",
        default_integrations=False,
        auto_enabling_integrations=False,
        data_collection=_COLLECT_NOTHING,
        max_request_body_size="never",
        max_breadcrumbs=0,
        attach_stacktrace=False,
        in_app_include=["app", "services", "scripts"],
        before_send=_filter,
        # Errors only. Logs, metrics and check-ins skip before_send; spans are
        # never made without a sample rate.
        traces_sample_rate=None,
        auto_session_tracking=False,
        send_client_reports=False,
        before_send_log=_drop,
        before_send_metric=_drop,
        before_send_check_in=_drop,
        # Explicit, so that SENTRY_* variables cannot turn them on.
        spotlight=False,
        debug=False,
    )


def _drop(_data: Any, _hint: Any) -> None:
    return None


def _filter(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    """The last step before sending. If it fails, the event is not sent."""
    try:
        hint["attachments"] = []  # the SDK would add them after this filter
        return _allowed(event)
    except Exception as exc:
        logger.error("Error event dropped: the filter failed (%s)", type(exc).__name__)
        return None


def _allowed(event: dict[str, Any]) -> dict[str, Any] | None:
    """A new event with the allowed fields only. Exception messages are left
    out: they can quote what a client wrote."""
    errors = (event.get("exception") or {}).get("values")
    if not errors:
        return None  # not an exception, e.g. capture_message
    allowed = {
        "event_id": event["event_id"],
        "timestamp": event["timestamp"],
        "platform": "python",
        "level": "error",
        "environment": event["environment"],
        "exception": {"values": [_allowed_error(error) for error in errors]},
    }
    if event.get("release"):
        allowed["release"] = event["release"]
    if (request := _request.get()) is not None:
        # From our own middleware, never from the event.
        method = request["scope"].get("method")
        method = method if method in _METHODS else "OTHER"
        route = _route_template(request["scope"])
        allowed["transaction"] = f"{method} {route}"
        allowed["tags"] = {
            "method": method,
            "route": route,
            "status_code": str(request["status"]),
        }
    return allowed


def _allowed_error(error: dict[str, Any]) -> dict[str, Any]:
    frames = (error.get("stacktrace") or {}).get("frames") or []
    return {
        "type": error["type"],
        "module": error.get("module"),
        "stacktrace": {"frames": [_allowed_frame(frame) for frame in frames]},
    }


def _allowed_frame(frame: dict[str, Any]) -> dict[str, Any]:
    allowed = {key: frame.get(key) for key in _FRAME_KEYS}
    allowed["in_app"] = bool(frame.get("in_app"))
    path = PurePath(allowed["filename"] or "")
    if path.is_absolute():  # it would show the server's folders
        allowed["filename"] = path.name
    return allowed


def _route_template(scope: Scope) -> str:
    """``/client/requests/{request_id}``, never the real path."""
    # FastAPI keeps the path with its router's prefix here; ``route.path``
    # alone may lack the prefix.
    context = (scope.get("fastapi") or {}).get("effective_route_context")
    return (
        getattr(context, "path", None)
        or getattr(scope.get("route"), "path", None)
        or "unmatched"
    )


def report_error(exc: Exception) -> None:
    """Report an unexpected error once. Never raises; does nothing when off."""
    if not sentry_sdk.is_initialized():
        return
    try:
        sentry_sdk.capture_exception(exc)
    except Exception as failure:
        logger.error("Error not reported (%s)", type(failure).__name__)


def flush_errors() -> None:
    """Wait briefly for reports still being sent, before the process ends."""
    if sentry_sdk.is_initialized():
        sentry_sdk.flush(timeout=FLUSH_SECONDS)


@contextmanager
def report_script_errors(settings: Settings) -> Iterator[None]:
    """For scripts run by cron: report an uncaught error, then let it end the
    script with a non-zero exit code as usual."""
    init_error_tracking(settings)
    try:
        yield
    except Exception as exc:
        report_error(exc)
        raise
    finally:
        flush_errors()


class ErrorReportingMiddleware:
    """Reports errors no handler dealt with, also after a response started
    streaming, and raises them again. Only the proxy middleware is outside it."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = {"scope": scope, "status": 500}

        async def send_noting_status(message: Message) -> None:
            if message["type"] == "http.response.start":
                request["status"] = message["status"]
            await send(message)

        token = _request.set(request)
        try:
            await self.app(scope, receive, send_noting_status)
        except ClientDisconnect:  # the browser left; not our error
            raise
        except Exception as exc:
            report_error(exc)
            raise
        finally:
            _request.reset(token)
