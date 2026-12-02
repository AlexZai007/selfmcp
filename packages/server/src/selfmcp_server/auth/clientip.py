"""Real client address behind a reverse proxy (per-IP limits, ``last_ip``; ARCH §5.4).

The peer address is trusted to report ``X-Forwarded-For`` only if it is inside
``AuthConfig.trusted_proxies``. The client is then the right-most XFF entry that is not
itself a trusted proxy, so a spoofed left part of the header is ignored.
``ClientIpMiddleware`` stores the result in a context variable for code without a request
object (the bearer verifier).
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from contextvars import ContextVar

from starlette.types import ASGIApp, Receive, Scope, Send

Network = ipaddress.IPv4Network | ipaddress.IPv6Network

_current: ContextVar[str | None] = ContextVar("selfmcp_client_ip", default=None)


def parse_networks(values: Iterable[str]) -> tuple[Network, ...]:
    return tuple(ipaddress.ip_network(v.strip(), strict=False) for v in values if v.strip())


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    value = value.strip()
    if value.startswith("[") and "]" in value:          # "[v6]:port"
        value = value[1:value.index("]")]
    elif value.count(":") == 1:                          # "v4:port"
        value = value.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _trusted(value: str, nets: tuple[Network, ...]) -> bool:
    addr = _ip(value)
    return addr is not None and any(addr in n for n in nets)


def resolve_client_ip(peer: str | None, forwarded_for: str | None,
                      trusted: tuple[Network, ...]) -> str:
    """Client address for rate limiting; ``peer`` is the TCP peer (``request.client.host``)."""
    peer = peer or "unknown"
    if not forwarded_for or not trusted or not _trusted(peer, trusted):
        return peer
    hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
    for hop in reversed(hops):
        if not _trusted(hop, trusted):
            addr = _ip(hop)
            return str(addr) if addr is not None else peer
    first = _ip(hops[0]) if hops else None  # every hop is a proxy: take the original one
    return str(first) if first is not None else peer


def scope_client_ip(scope: Scope, trusted: tuple[Network, ...]) -> str:
    client = scope.get("client")
    peer = client[0] if client else None
    parts = [v.decode("latin-1") for k, v in scope.get("headers", [])
             if k.lower() == b"x-forwarded-for"]
    xff = ", ".join(parts) if parts else None
    return resolve_client_ip(peer, xff, trusted)


def current_client_ip() -> str | None:
    """Client address of the request being handled, if ``ClientIpMiddleware`` is installed."""
    return _current.get()


class ClientIpMiddleware:
    def __init__(self, app: ASGIApp, *, trusted: tuple[Network, ...]) -> None:
        self.app, self.trusted = app, trusted

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        token = _current.set(scope_client_ip(scope, self.trusted))
        try:
            await self.app(scope, receive, send)
        finally:
            _current.reset(token)
