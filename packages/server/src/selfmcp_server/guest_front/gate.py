"""The ``/s/<token>`` gate (ARCH §15A.2; ADR 0088 #1, #3, #5, #13; critique G1, G3, G7, G9,
G22).

For every request: token-shaped segment? -> unknown-token limiter per IP (before any
database lookup) -> ``SpaceService.resolve_link`` by hash, no cache (unknown, expired and
revoked links all get the same 404) -> guest sign-in paths go to ``auth.guest`` with the
resolved link -> the MCP endpoint authenticates the guest (guest token, or the link's
anonymous guest when login is off; owner credentials are ignored) and runs inside a cancel
scope registered with the ``LinkRegistry``, so a revoke closes open streams at once.
The token itself is registered with the log scrubber and never stored or logged.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from selfmcp_core.contracts.spaces import (
    SHARE_PATH_PREFIX,
    LinkGone,
    ShareLink,
    parse_share_path,
    safe_display_name,
)
from selfmcp_core.scrub import register_secret
from selfmcp_server.auth import guest as guest_auth
from selfmcp_server.guest_front.deps import M7Deps
from selfmcp_server.guest_front.quota import UnknownTokenLimiter
from selfmcp_server.guest_front.sdk import SCOPE_KEY
from selfmcp_server.guest_front.server import GuestRequest

log = logging.getLogger(__name__)

PRM_PREFIX = "/.well-known/oauth-protected-resource"
ASM_PREFIX = "/.well-known/oauth-authorization-server"
OIDC_PREFIX = "/.well-known/openid-configuration"
GUEST_HEADERS = [(b"referrer-policy", b"no-referrer"), (b"x-content-type-options", b"nosniff")]


def _not_found() -> Response:
    return PlainTextResponse("Not found.", status_code=404,
                             headers={"Cache-Control": "no-store"})


class GuestGate:
    def __init__(self, services: Callable[[], Any], inner: ASGIApp, *, public_url: str,
                 limiter: UnknownTokenLimiter | None = None) -> None:
        self._services = services
        self.m7 = M7Deps(services)
        self.inner = inner
        self.public_url = public_url.rstrip("/")
        self.limiter = limiter or UnknownTokenLimiter()
        # tokens the scrubber already knows (by hash; a rotated link gets its new token
        # added). Revoked tokens stay redacted: over-redacting a dead token is harmless.
        self._registered: set[bytes] = set()

    @property
    def services(self) -> Any:
        return self._services()

    @staticmethod
    def _ip(scope: Scope) -> str:
        try:
            from selfmcp_server.auth.clientip import current_client_ip

            ip = current_client_ip()
        except ImportError:
            ip = None
        client = scope.get("client")
        return ip or (client[0] if client else "unknown")

    @staticmethod
    def _split(path: str) -> tuple[str, str]:
        """(share path, forced rest) for the RFC 9728/8414 path-inserted metadata URLs."""
        for prefix, rest in ((PRM_PREFIX, "/.well-known/oauth-protected-resource"),
                             (ASM_PREFIX, "/.well-known/oauth-authorization-server"),
                             (OIDC_PREFIX, "/.well-known/openid-configuration")):
            if path.startswith(prefix + SHARE_PATH_PREFIX):
                return path[len(prefix):], rest
        return path, ""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        send = _with_headers(send)
        share_path, forced = self._split(scope.get("path", ""))
        ip = self._ip(scope)
        wait = self.limiter.blocked(ip)
        if wait is not None:
            await PlainTextResponse("Too many requests.", status_code=429, headers={
                "Retry-After": str(int(wait)), "Cache-Control": "no-store"})(
                scope, receive, send)
            return
        parsed = parse_share_path(share_path)
        spaces = self.m7.service
        if parsed is None or spaces is None:
            self.limiter.miss(ip)
            await _not_found()(scope, receive, send)
            return
        token, rest = parsed
        try:
            link: ShareLink = await spaces.resolve_link(token)
        except LinkGone:
            self.limiter.miss(ip)
            await _not_found()(scope, receive, send)
            return
        seen = hashlib.sha256(token.encode()).digest()
        if seen not in self._registered:  # once per token, not on every request
            register_secret(token)  # G21: any echo of the token in a log line is redacted
            self._registered.add(seen)
        resource = f"{self.public_url}{SHARE_PATH_PREFIX}{token}"
        rest = forced or rest
        auth = self.services.guest_auth
        if rest not in ("", "/"):
            resp = None
            if auth is not None:
                resp = await guest_auth.handle(
                    Request(scope, receive), rest, link, auth=auth, issuer=resource,
                    public_url=self.public_url, space_title=self._title(link))
            await (resp or _not_found())(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        principal = (await auth.principal_for(link, headers.get("authorization"))
                     if auth is not None else None)
        if principal is None:
            await self._challenge(token)(scope, receive, send)
            return
        inner_scope = dict(scope)
        inner_scope[SCOPE_KEY] = GuestRequest(principal, link)
        # the SDK never sees a credential (G7): the gate already decided who this is
        inner_scope["headers"] = [(k, v) for k, v in scope.get("headers", [])
                                  if k.lower() not in (b"authorization", b"cookie")]
        await self._run(link, inner_scope, receive, send)

    def _title(self, link: ShareLink) -> Callable[[], Awaitable[str]]:
        async def title() -> str:
            space = await self.m7.space(link.space_id)
            return safe_display_name(space.title) or "a shared space"
        return title

    def _challenge(self, token: str) -> Response:
        meta = f"{self.public_url}{PRM_PREFIX}{SHARE_PATH_PREFIX}{token}"
        return JSONResponse({"error": "invalid_token",
                             "error_description": "Sign in to use this shared space."},
                            status_code=401, headers={
                                "WWW-Authenticate": f'Bearer error="invalid_token", '
                                                    f'resource_metadata="{meta}"',
                                "Cache-Control": "no-store"})

    async def _run(self, link: ShareLink, scope: Scope, receive: Receive, send: Send) -> None:
        registry = self.m7.registry
        started = False

        async def tracked(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        with anyio.CancelScope() as cs:
            unregister = registry.register(link.id, cs.cancel) if registry is not None \
                else (lambda: None)
            try:
                await self.inner(scope, receive, tracked)
            finally:
                unregister()
        if cs.cancelled_caught:
            log.info("guest stream closed by revoke", extra={"fields": {"event": "revoked"}})
            if not started:
                await _not_found()(scope, receive, send)


def _with_headers(send: Send) -> Send:
    """Every response under ``/s/`` carries ``Referrer-Policy: no-referrer`` (G1)."""

    async def wrapped(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = [h for h in message.get("headers", [])
                       if h[0].lower() not in (b"referrer-policy", b"x-content-type-options")]
            message = {**message, "headers": [*headers, *GUEST_HEADERS]}
        await send(message)

    return wrapped
