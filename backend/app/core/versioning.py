"""The /v1 API prefix and the deprecated unversioned paths (SCRUM-568).

``app.main`` mounts the same routers under ``/v1`` and at the original paths.
The original paths keep working until the sunset date and say so in every
response. See docs/api-versioning.md.
"""

from datetime import UTC, date, datetime, time
from email.utils import format_datetime
from urllib.parse import quote

from starlette._utils import get_route_path  # what the router itself matches on
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

V1_PREFIX = "/v1"
# When the unversioned paths became deprecated (RFC 9745).
UNVERSIONED_DEPRECATED_ON = date(2026, 12, 25)
# Not part of the versioned API: the health checks and the API docs.
UNVERSIONED_ONLY = frozenset(
    {
        "/health",
        "/health/ready",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
        "/openapi.json",
    }
)


def without_version(path: str) -> str:
    """``/v1/auth/login`` -> ``/auth/login``; other paths are unchanged."""
    return path[len(V1_PREFIX) :] if path.startswith(f"{V1_PREFIX}/") else path


def api_path(scope: Scope) -> str:
    """The request path without the ASGI ``root_path`` (set when the app is served
    under a prefix, which servers put in front of ``path``) and without ``/v1``.
    Use it before comparing a request path, so every mount is treated the same."""
    return without_version(get_route_path(scope))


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
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = get_route_path(scope)
        if path in UNVERSIONED_ONLY or without_version(path) != path:
            await self.app(scope, receive, send)
            return
        # Encoded here, not copied from raw_path: a server may accept characters
        # such as > ; , " unencoded, and they would break out of the <...>.
        root_path = scope.get("root_path", "").rstrip("/")
        successor = quote(f"{root_path}{V1_PREFIX}{path}", safe="/")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start" and "endpoint" in scope:
                headers = MutableHeaders(scope=message)
                headers["Deprecation"] = self.deprecation
                headers["Sunset"] = self.sunset
                headers.append("Link", f'<{successor}>; rel="successor-version"')
            await send(message)

        await self.app(scope, receive, send_with_headers)
