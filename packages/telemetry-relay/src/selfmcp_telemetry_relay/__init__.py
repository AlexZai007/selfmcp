"""SelfMCP statistics relay (ARCH §12.2, S23; ADR 0074 #6, ADR 0075).

Stateless: accepts ``POST /v1/stats`` bodies that pass
``selfmcp_core.contracts.stats.parse_relay_body``, forwards the body with only the
headers in ``RELAY_FORWARD_HEADERS`` to the collector, and never logs, stores or forwards
the client address (no access log, no proxy headers, no forwarded-for). Nobody hosts it
yet (ADR 0002 Q4, B8); tests run it locally.
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from selfmcp_core.contracts.stats import (
    RELAY_FORWARD_HEADERS,
    RELAY_MAX_BYTES,
    RELAY_PATH,
    PayloadError,
    parse_relay_body,
)

__version__ = "0.1.0.dev0"
__all__ = ["RelayConfig", "config_from_env", "create_app", "main"]

log = logging.getLogger("selfmcp_telemetry_relay")
COLLECTOR_ENV = "SELFMCP_RELAY_COLLECTOR_URL"
ALLOW_LIST_ENV = "SELFMCP_RELAY_ALLOW_LIST"  # comma-separated catalog ids (TELEMETRY.md)


async def _body(request: Request) -> bytes | None:
    """Read at most ``RELAY_MAX_BYTES``; ``None`` when the body is larger."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > RELAY_MAX_BYTES):
        return None
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > RELAY_MAX_BYTES:
            return None
    return bytes(buf)


def create_app(collector_url: str, *, allow_list: Sequence[str] | None = None,
               client: httpx.AsyncClient | None = None) -> Starlette:
    """The relay. ``client`` is injectable for tests (``httpx.MockTransport``)."""
    http = client or httpx.AsyncClient(timeout=10.0, follow_redirects=False)
    allowed = list(allow_list) if allow_list is not None else None

    async def stats(request: Request) -> Response:
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return PlainTextResponse("content-type must be application/json", 415)
        body = await _body(request)
        if body is None:
            return PlainTextResponse("payload too large", 413)
        try:
            parse_relay_body(body, allowed)
        except PayloadError:
            return PlainTextResponse("payload does not match the published schema", 400)
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() in RELAY_FORWARD_HEADERS}
        try:
            r = await http.post(collector_url, content=body, headers=headers)
        except httpx.HTTPError:
            log.warning("collector unreachable")
            return PlainTextResponse("collector unreachable", 502)
        if r.status_code >= 300:
            return PlainTextResponse("collector refused", 502)
        return Response(status_code=204)

    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok")

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        yield
        if client is None:
            await http.aclose()

    return Starlette(routes=[Route(RELAY_PATH, stats, methods=["POST"]),
                             Route("/healthz", healthz, methods=["GET"])],
                     lifespan=lifespan)


@dataclass(frozen=True)
class RelayConfig:
    collector_url: str
    allow_list: tuple[str, ...]
    host: str
    port: int


def config_from_env(env: Mapping[str, str]) -> RelayConfig:
    """The process settings; refuses to start without the catalog allow-list (an empty or
    missing one would let any catalog id through, ADR 0084) or with a collector that is
    not https (plain http only to a loopback collector)."""
    collector = env.get(COLLECTOR_ENV, "").strip()
    if not collector:
        raise SystemExit(f"set {COLLECTOR_ENV}")
    u = urlsplit(collector)
    loopback = u.hostname in ("127.0.0.1", "::1", "localhost")
    if not u.hostname or not (u.scheme == "https" or (u.scheme == "http" and loopback)):
        raise SystemExit(f"{COLLECTOR_ENV} must be an https URL (http only on loopback)")
    allow = tuple(a.strip() for a in env.get(ALLOW_LIST_ENV, "").split(",") if a.strip())
    if not allow:
        raise SystemExit(f"set {ALLOW_LIST_ENV} (comma-separated catalog ids, TELEMETRY.md)")
    return RelayConfig(collector_url=collector, allow_list=allow,
                       host=env.get("SELFMCP_RELAY_HOST", "127.0.0.1"),
                       port=int(env.get("SELFMCP_RELAY_PORT", "8090")))


def main() -> None:  # pragma: no cover - process entry
    import uvicorn

    cfg = config_from_env(os.environ)
    app = create_app(cfg.collector_url, allow_list=cfg.allow_list)
    # no access log and no proxy headers: the client address is never read or written
    uvicorn.run(app, host=cfg.host, port=cfg.port, access_log=False, proxy_headers=False,
                server_header=False, date_header=False, log_config=None)
