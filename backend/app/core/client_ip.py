"""The real client address behind a reverse proxy (SCRUM-541).

The per-IP limits read ``request.client.host``. Behind a proxy that is the
proxy's address, and the client's is in ``X-Forwarded-For``. Anyone can send
that header, and a proxy that appends keeps what the client sent on the left,
so only the entries added by our own proxies, counted from the right, can be
believed.
"""

from __future__ import annotations

from ipaddress import ip_address

from starlette.types import ASGIApp, Receive, Scope, Send


def forwarded_client_ip(header_values: list[str], hops: int) -> str | None:
    """The ``hops``-th address from the right, or None if there is no such
    entry or it is not an IP address. Never falls back to another entry."""
    if hops < 1:
        return None
    # Repeated headers are one list, in order (RFC 9110, 5.3).
    entries = ",".join(header_values).split(",")
    if len(entries) < hops:
        return None
    try:
        return str(ip_address(entries[-hops].strip()))
    except ValueError:
        return None


class TrustedProxyMiddleware:
    """Set ``request.client`` from ``X-Forwarded-For``, trusting ``hops`` proxies.

    ``hops=0`` ignores the header. Otherwise the app must only be reachable
    through that many proxies, each appending the address it saw. A header
    without a usable entry leaves the connection's own address.
    """

    def __init__(self, app: ASGIApp, hops: int = 0) -> None:
        self.app = app
        self.hops = hops

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.hops > 0 and scope["type"] in ("http", "websocket"):
            values = [
                value.decode("latin-1")
                for name, value in scope["headers"]
                if name == b"x-forwarded-for"
            ]
            client_ip = forwarded_client_ip(values, self.hops)
            if client_ip is not None:
                # In place, so uvicorn's access log shows the same address.
                scope["client"] = (client_ip, 0)
        await self.app(scope, receive, send)
