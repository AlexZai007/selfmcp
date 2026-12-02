"""CSRF defence in depth for browser-facing state changes (ARCH §5.4, S15).

``sslip.io`` hosts are same-site with each other, so SameSite cookies prove nothing.
Every unsafe request to a protected path must carry ``Origin`` equal to our own origin
**and** ``Sec-Fetch-Site: same-origin``; handlers additionally check a CSRF token.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Receive, Scope, Send

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
DEFAULT_PROTECTED = ("/oauth/authorize", "/panel", "/approve")


def origin_of(url: str) -> str:
    u = urlsplit(url)
    port = u.port
    default = {"http": 80, "https": 443}.get(u.scheme)
    host = (u.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    return f"{u.scheme}://{host}" + (f":{port}" if port and port != default else "")


class OriginGuardMiddleware:
    def __init__(self, app: ASGIApp, *, public_url: str,
                 protected: Iterable[str] = DEFAULT_PROTECTED) -> None:
        self.app = app
        self.origin = origin_of(public_url)
        self.protected = tuple(protected)

    def _applies(self, path: str) -> bool:
        return any(path == p or path.startswith(p.rstrip("/") + "/") for p in self.protected)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (scope["type"] != "http" or scope["method"] in SAFE_METHODS
                or not self._applies(scope["path"])):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        origin = headers.get("origin", "")
        site = headers.get("sec-fetch-site", "")
        if not origin or origin_of(origin) != self.origin:
            await _deny(send, "cross-origin request rejected (Origin)")
            return
        if site != "same-origin":
            await _deny(send, "cross-origin request rejected (Sec-Fetch-Site)")
            return
        await self.app(scope, receive, send)


async def _deny(send: Send, message: str) -> None:
    body = json.dumps({"error": "forbidden", "error_description": message}).encode()
    await send({"type": "http.response.start", "status": 403,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                            (b"cache-control", b"no-store")]})
    await send({"type": "http.response.body", "body": body})
