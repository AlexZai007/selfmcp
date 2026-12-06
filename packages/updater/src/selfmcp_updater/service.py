"""The updater process: settings, wiring, the daemon loop and its small HTTP API
(ADR 0076). ``selfmcp-updater serve`` runs both in one event loop.

API (core network only, bearer ``SELFMCP_UPDATER_TOKEN``; the panel is the only client):
``GET /v1/state``, ``POST /v1/hold`` ``{"held": bool}``, ``POST /v1/check``,
``POST /v1/apply-now`` (202: runs in the background), ``GET /healthz`` (no token).
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from selfmcp_core.contracts.updater import utcnow
from selfmcp_updater.compose import (
    Compose,
    ComposeAppOps,
    ComposeMigrator,
    ComposeSnapshots,
    ComposeStack,
)
from selfmcp_updater.driver import CheckOutcome, NotInitialised, Updater
from selfmcp_updater.feed import FeedError, feed_from_url
from selfmcp_updater.host import HostDir
from selfmcp_updater.minisign import Ed25519Verifier
from selfmcp_updater.store import Busy, FileUpdaterStore

log = logging.getLogger(__name__)

LOOP_EVERY_S = 300.0
MAX_BODY = 1024


@dataclass(frozen=True)
class UpdaterSettings:
    data_dir: Path = Path("/var/lib/selfmcp-updater")
    stack_dir: Path = Path("/opt/selfmcp")
    feed: str = ""
    token: str = ""
    listen: str = "0.0.0.0:8095"
    host_dir: Path | None = None  # shared by every stack's updater on the host (ADR 0106)
    tick_s: float = LOOP_EVERY_S
    utc_offset: timedelta = field(default_factory=lambda: timedelta(
        seconds=time.localtime().tm_gmtoff))

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> UpdaterSettings:
        e = dict(os.environ if env is None else env)
        kw: dict[str, Any] = {}
        if e.get("SELFMCP_UPDATER_DATA"):
            kw["data_dir"] = Path(e["SELFMCP_UPDATER_DATA"])
        if e.get("SELFMCP_STACK_DIR"):
            kw["stack_dir"] = Path(e["SELFMCP_STACK_DIR"])
        if e.get("SELFMCP_UPDATER_HOST_DIR"):
            kw["host_dir"] = Path(e["SELFMCP_UPDATER_HOST_DIR"])
        if e.get("SELFMCP_UPDATER_TICK_S"):  # how often `due()` is asked; tests shorten it
            kw["tick_s"] = max(1.0, float(e["SELFMCP_UPDATER_TICK_S"]))
        if e.get("SELFMCP_UPDATER_UTC_OFFSET_MIN"):
            kw["utc_offset"] = timedelta(minutes=int(e["SELFMCP_UPDATER_UTC_OFFSET_MIN"]))
        return cls(feed=e.get("SELFMCP_UPDATER_FEED", ""),
                   token=e.get("SELFMCP_UPDATER_TOKEN", ""),
                   listen=e.get("SELFMCP_UPDATER_LISTEN", "0.0.0.0:8095"),
                   **kw)


class _NoFeed:
    async def fetch(self, channel: str) -> tuple[bytes, str]:
        raise FeedError("no release feed is configured yet (SELFMCP_UPDATER_FEED)")


def build_updater(s: UpdaterSettings) -> tuple[Updater, FileUpdaterStore, ComposeStack]:
    store = FileUpdaterStore(s.data_dir)
    compose = Compose(s.stack_dir)
    stack = ComposeStack(compose)
    feed = feed_from_url(s.feed, compose.docker_cmd) if s.feed else _NoFeed()
    up = Updater(store=store, feed=feed,
                 verifier=Ed25519Verifier(), stack=stack,
                 snapshots=ComposeSnapshots(compose, s.data_dir / "snapshots"),
                 migrator=ComposeMigrator(compose), ops=ComposeAppOps(compose),
                 utc_offset=s.utc_offset,
                 host=HostDir(s.host_dir) if s.host_dir else None)
    return up, store, stack


class Daemon:
    """One ``Updater``; every run takes the store's file lock, so a CLI command in another
    process and the daemon never apply at the same time."""

    def __init__(self, up: Updater, store: FileUpdaterStore,
                 tick_s: float = LOOP_EVERY_S) -> None:
        self.up, self.store, self.tick_s = up, store, tick_s
        self.task: asyncio.Task[CheckOutcome | None] | None = None
        self.last: CheckOutcome | None = None

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()

    async def _run(self, fn: Callable[[], Awaitable[CheckOutcome]]) -> CheckOutcome | None:
        try:
            with self.store.lock():
                self.up._state = None  # reload: a CLI command may have changed it
                self.last = await fn()
                log.info("updater run", extra={"fields": {"outcome": self.last.outcome}})
                return self.last
        except Busy:
            return None
        except NotInitialised as exc:
            self.last = CheckOutcome("not_initialised", str(exc))
            return self.last

    def start(self, *, manual: bool = False) -> bool:
        if self.busy:
            return False
        self.task = asyncio.get_running_loop().create_task(
            self._run(lambda: self.up.check(manual=manual)), name="updater-check")
        return True

    async def tick(self) -> None:
        try:
            self.up._state = None
            due = self.up.due()
        except NotInitialised:
            return
        if due:
            self.start()

    async def loop(self, every: float | None = None) -> None:
        every = self.tick_s if every is None else every
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("updater tick failed")
            await asyncio.sleep(every)

    def hold(self, held: bool) -> None:
        if self.busy:  # same process and loop: the running check saves it with the rest
            self.up.hold(held)
            return
        with self.store.lock():
            self.up._state = None
            self.up.hold(held)

    def state_json(self) -> dict[str, Any]:
        self.up._state = None if not self.busy else self.up._state
        s = self.up.state
        out = s.to_json()
        out["busy"] = self.busy
        out["frozen"] = s.frozen(utcnow())
        out["last_outcome"] = self.last.to_json() if self.last else None
        rel = self.up.last_release
        out["pending_changelog"] = rel.changelog if rel is not None and s.pending is not None \
            and s.pending.seq == rel.seq else ""
        return out


def build_api(d: Daemon, token: str) -> Starlette:
    if len(token) < 32:
        raise SystemExit("SELFMCP_UPDATER_TOKEN must be set (32+ characters)")

    def authed(req: Request) -> bool:
        got = req.headers.get("authorization", "")
        return hmac.compare_digest(got.encode(), f"Bearer {token}".encode())

    async def guard(req: Request, fn: Callable[[], Awaitable[Response]]) -> Response:
        if not authed(req):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if int(req.headers.get("content-length") or 0) > MAX_BODY:
            return JSONResponse({"error": "too_large"}, status_code=413)
        return await fn()

    async def state(req: Request) -> Response:
        async def go() -> Response:
            try:
                return JSONResponse(d.state_json())
            except NotInitialised as exc:
                return JSONResponse({"error": "not_initialised", "message": str(exc)},
                                    status_code=409)
        return await guard(req, go)

    async def hold(req: Request) -> Response:
        async def go() -> Response:
            body = await req.body()
            try:
                held = json.loads(body[:MAX_BODY] or b"{}").get("held")
            except ValueError:
                held = None
            if not isinstance(held, bool):
                return JSONResponse({"error": "held must be true or false"}, status_code=400)
            try:
                d.hold(held)
            except Busy:
                return JSONResponse({"error": "busy"}, status_code=409)
            return JSONResponse({"held": held})
        return await guard(req, go)

    def kick(manual: bool) -> Callable[[Request], Awaitable[Response]]:
        async def handler(req: Request) -> Response:
            async def go() -> Response:
                started = d.start(manual=manual)
                return JSONResponse({"started": started}, status_code=202 if started else 409)
            return await guard(req, go)
        return handler

    async def healthz(req: Request) -> Response:
        return JSONResponse({"status": "ok", "busy": d.busy})

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        task = asyncio.get_running_loop().create_task(d.loop(), name="updater-loop")
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    return Starlette(routes=[
        Route("/healthz", healthz),
        Route("/v1/state", state),
        Route("/v1/hold", hold, methods=["POST"]),
        Route("/v1/check", kick(False), methods=["POST"]),
        Route("/v1/apply-now", kick(True), methods=["POST"]),
    ], lifespan=lifespan)
