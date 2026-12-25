"""The /v1 API prefix and the deprecated unversioned paths (SCRUM-568).

``app.main`` mounts the same routers under ``/v1`` and at the original paths.
The original paths keep working until the sunset date and say so in every
response. See docs/api-versioning.md.
"""

from datetime import UTC, date, datetime, time
from email.utils import format_datetime

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

V1_PREFIX = "/v1"
# When the unversioned paths became deprecated (RFC 9745).
UNVERSIONED_DEPRECATED_ON = date(2026, 12, 25)
# Not part of the versioned API: the container health check and the API docs.
UNVERSIONED_ONLY = frozenset(
    {"/health", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
)


def without_version(path: str) -> str:
    """``/v1/auth/login`` -> ``/auth/login``; other paths are unchanged. Use it
    before comparing a request path, so both mounts are treated the same."""
    return path[len(V1_PREFIX) :] if path.startswith(f"{V1_PREFIX}/") else path


def _midnight_utc(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


class UnversionedDeprecationMiddleware:
    """Add ``Deprecation``, ``Sunset`` and ``Link`` to every response of an
    unversioned API route, errors included.

    Must be the innermost middleware: routing writes the matched endpoint into
    the scope passed down from here, which is how an API route is told apart
    from an unknown URL.
    """

    def __init__(self, app: ASGIApp, *, sunset: date) -> None:
        self.app = app
        deprecated_at = int(_midnight_utc(UNVERSIONED_DEPRECATED_ON).timestamp())
        self.deprecation = f"@{deprecated_at}"
        self.sunset = format_datetime(_midnight_utc(sunset), usegmt=True)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["path"] in UNVERSIONED_ONLY
            or without_version(scope["path"]) != scope["path"]
        ):
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start" and "endpoint" in scope:
                headers = MutableHeaders(scope=message)
                headers["Deprecation"] = self.deprecation
                headers["Sunset"] = self.sunset
                # The path as sent (still percent-encoded), without the query.
                raw_path = scope["raw_path"].split(b"?")[0].decode("latin-1")
                headers.append(
                    "Link", f'<{V1_PREFIX}{raw_path}>; rel="successor-version"'
                )
            await send(message)

        await self.app(scope, receive, send_with_headers)
