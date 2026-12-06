"""SelfMCP statistics collector (ADR 0105; docs/TELEMETRY.md).

``POST /v1/stats`` (the daily report) and ``POST /v1/heartbeat`` accept only the published
shapes (``selfmcp_core.contracts.stats``), keep each once per (id, day / hour) and answer
``204``. The client address is used for one thing only: a per-address request limit kept
in memory as a keyed hash (the key is random per process); it is never logged, stored or
forwarded. No access log, no proxy headers in uvicorn.

``GET <dashboard path>`` (default ``/stats``) is the owner's dashboard. It is off unless
one of these is set: ``SELFMCP_COLLECTOR_DASHBOARD_PROXY_SECRET`` (the console's front
proxy, after its own owner sign-in, sends it in ``x-selfmcp-dashboard-auth``) or
``SELFMCP_COLLECTOR_DASHBOARD_PASSWORD`` (HTTP basic auth, user ``owner``; the fallback
until the console's auth is in front).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import os
import secrets
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, Response
from starlette.routing import Route

from selfmcp_core.contracts.stats import (
    HEARTBEAT_MAX_BYTES,
    HEARTBEAT_PATH,
    RELAY_MAX_BYTES,
    RELAY_PATH,
    PayloadError,
    parse_heartbeat_body,
    parse_relay_body,
)
from selfmcp_telemetry_relay.dashboard import CSP, render
from selfmcp_telemetry_relay.store import CollectorStore

__all__ = ["CollectorConfig", "RateLimiter", "config_from_env", "create_collector_app",
           "main"]

DB_ENV = "SELFMCP_COLLECTOR_DB"
ALLOW_LIST_ENV = "SELFMCP_RELAY_ALLOW_LIST"
PASSWORD_ENV = "SELFMCP_COLLECTOR_DASHBOARD_PASSWORD"  # noqa: S105 - a variable name
PROXY_SECRET_ENV = "SELFMCP_COLLECTOR_DASHBOARD_PROXY_SECRET"  # noqa: S105 - a name
PROXY_HEADER = "x-selfmcp-dashboard-auth"
MIN_SECRET = 20
SECURITY_HEADERS = {"content-security-policy": CSP, "x-content-type-options": "nosniff",
                    "referrer-policy": "no-referrer", "cache-control": "no-store",
                    "x-frame-options": "DENY"}


class RateLimiter:
    """Fixed hourly window per client address. Addresses are kept only as an HMAC under
    a random per-process key, only for the current window."""

    def __init__(self, per_hour: int, clock: Callable[[], float] = time.time) -> None:
        self.per_hour = per_hour
        self.clock = clock
        self._key = secrets.token_bytes(32)
        self._window = -1
        self._seen: dict[bytes, int] = {}

    def allow(self, address: str) -> bool:
        window = int(self.clock()) // 3600
        if window != self._window:
            self._window, self._seen = window, {}
        k = hmac.new(self._key, address.encode(), hashlib.sha256).digest()[:16]
        n = self._seen.get(k, 0) + 1
        self._seen[k] = n
        return n <= self.per_hour


def client_address(request: Request, trust_forwarded: bool) -> str:
    """The sender's address, for the limiter only. Behind the project's own Caddy, the last
    ``x-forwarded-for`` entry is the one Caddy saw (it appends)."""
    if trust_forwarded:
        xff = request.headers.get("x-forwarded-for", "")
        last = xff.rsplit(",", 1)[-1].strip()
        if last:
            return last
    return request.client.host if request.client else "unknown"


async def _body(request: Request, limit: int) -> bytes | None:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > limit):
        return None
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            return None
    return bytes(buf)


@dataclass(frozen=True)
class CollectorConfig:
    db: Path
    allow_list: tuple[str, ...]
    host: str = "127.0.0.1"
    port: int = 8091
    trust_forwarded: bool = False
    per_hour: int = 240
    dashboard_path: str = "/stats"
    password: str | None = None
    proxy_secret: str | None = None


def create_collector_app(store: CollectorStore, *, allow_list: Sequence[str],
                         per_hour: int = 240, trust_forwarded: bool = False,
                         dashboard_path: str = "/stats", password: str | None = None,
                         proxy_secret: str | None = None,
                         now: Callable[[], datetime] = lambda: datetime.now(UTC),
                         limiter: RateLimiter | None = None) -> Starlette:
    allowed = list(allow_list)
    limit = limiter or RateLimiter(per_hour)
    auth_limit = RateLimiter(30)  # failed dashboard sign-ins per address and hour

    def maybe_prune(t: datetime) -> None:
        if store.pruned_on() != t.date().isoformat():
            store.prune(t)

    async def accept(request: Request, max_bytes: int,
                     handle: Callable[[bytes, datetime], bool]) -> Response:
        if not limit.allow(client_address(request, trust_forwarded)):
            return PlainTextResponse("too many requests", 429)
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return PlainTextResponse("content-type must be application/json", 415)
        body = await _body(request, max_bytes)
        if body is None:
            return PlainTextResponse("payload too large", 413)
        t = now()
        try:
            await run_in_threadpool(handle, body, t)
        except PayloadError:
            return PlainTextResponse("payload does not match the published schema", 400)
        await run_in_threadpool(maybe_prune, t)
        return Response(status_code=204)

    async def stats(request: Request) -> Response:
        return await accept(request, RELAY_MAX_BYTES, lambda b, t: store.add_daily(
            parse_relay_body(b, allowed), t))

    async def heartbeat(request: Request) -> Response:
        return await accept(request, HEARTBEAT_MAX_BYTES, lambda b, t: store.add_heartbeat(
            parse_heartbeat_body(b), t))

    def authorised(request: Request) -> bool:
        if proxy_secret:
            got = request.headers.get(PROXY_HEADER, "")
            if got and hmac.compare_digest(got.encode(), proxy_secret.encode()):
                return True
        if password:
            auth = request.headers.get("authorization", "")
            if auth[:6].lower() == "basic ":
                try:
                    user, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
                except (ValueError, UnicodeDecodeError):
                    return False
                return hmac.compare_digest(user.encode(), b"owner") & hmac.compare_digest(
                    pw.encode(), password.encode())
        return False

    async def dashboard(request: Request) -> Response:
        if not (password or proxy_secret):
            return PlainTextResponse("not found", 404)
        if not authorised(request):
            if not auth_limit.allow(client_address(request, trust_forwarded)):
                return PlainTextResponse("too many requests", 429)
            headers = {"www-authenticate": 'Basic realm="SelfMCP usage"'} if password else {}
            return PlainTextResponse("sign in", 401, headers=headers)
        span = request.query_params.get("span", "30d")
        html = await run_in_threadpool(render, store, now(), span)
        return HTMLResponse(html, headers=SECURITY_HEADERS)

    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok")

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        yield
        store.close()

    path = "/" + dashboard_path.strip("/")
    return Starlette(routes=[
        Route(RELAY_PATH, stats, methods=["POST"]),
        Route(HEARTBEAT_PATH, heartbeat, methods=["POST"]),
        Route(path, dashboard, methods=["GET"]),
        Route(path + "/", dashboard, methods=["GET"]),
        Route("/healthz", healthz, methods=["GET"]),
    ], lifespan=lifespan)


def config_from_env(env: Mapping[str, str]) -> CollectorConfig:
    allow = tuple(a.strip() for a in env.get(ALLOW_LIST_ENV, "").split(",") if a.strip())
    if not allow:
        raise SystemExit(f"set {ALLOW_LIST_ENV} (comma-separated catalog ids, TELEMETRY.md)")
    password = env.get(PASSWORD_ENV) or None
    proxy = env.get(PROXY_SECRET_ENV) or None
    for name, v in ((PASSWORD_ENV, password), (PROXY_SECRET_ENV, proxy)):
        if v is not None and len(v) < MIN_SECRET:
            raise SystemExit(f"{name} must be at least {MIN_SECRET} characters")
    return CollectorConfig(
        db=Path(env.get(DB_ENV, "/var/lib/selfmcp-collector/stats.sqlite3")),
        allow_list=allow, host=env.get("SELFMCP_COLLECTOR_HOST", "127.0.0.1"),
        port=int(env.get("SELFMCP_COLLECTOR_PORT", "8091")),
        trust_forwarded=env.get("SELFMCP_COLLECTOR_TRUST_FORWARDED", "0") == "1",
        per_hour=int(env.get("SELFMCP_COLLECTOR_RATE_PER_HOUR", "240")),
        dashboard_path=env.get("SELFMCP_COLLECTOR_DASHBOARD_PATH", "/stats"),
        password=password, proxy_secret=proxy)


def main() -> None:  # pragma: no cover - process entry
    import uvicorn

    cfg = config_from_env(os.environ)
    app = create_collector_app(
        CollectorStore(cfg.db), allow_list=cfg.allow_list, per_hour=cfg.per_hour,
        trust_forwarded=cfg.trust_forwarded, dashboard_path=cfg.dashboard_path,
        password=cfg.password, proxy_secret=cfg.proxy_secret)
    uvicorn.run(app, host=cfg.host, port=cfg.port, access_log=False, proxy_headers=False,
                server_header=False, date_header=False, log_config=None)
