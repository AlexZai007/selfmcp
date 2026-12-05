"""Upstream registry (ARCH §4.2): remote upstreams from settings/CLI + in-process builtins.

Connect = persist the upstream row -> ``tools/list`` -> ``CatalogStore.sync_upstream`` ->
``catalog_changed`` event. Upstream ``list_changed`` and an hourly re-list trigger the
same sync. Every error string stored or reported is scrubbed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from selfmcp_core.contracts import (
    CatalogDiff,
    CatalogStore,
    EventBus,
    SecretResolver,
    ToolProvider,
    UpstreamHealth,
)
from selfmcp_core.scrub import default_scrubber
from selfmcp_server.gateway.effects import EFFECTS
from selfmcp_server.gateway.settings import GatewaySettings, RemoteSpec
from selfmcp_server.gateway.store import GatewayStore, UpstreamRecord
from selfmcp_server.gateway.upstream_remote import RemoteUpstream

log = logging.getLogger(__name__)
NS_RE = re.compile(r"^[a-z][a-z0-9]{0,11}$")  # ARCH §3.6: <ns> <= 12 chars


class RegistryError(ValueError):
    pass


def upstream_id(ns: str) -> str:
    return f"u_{ns}"


async def publish_catalog_changed(bus: EventBus | None, version: int) -> None:
    if bus is None:
        return
    try:
        await bus.publish("catalog_changed", version)
    except RuntimeError:
        # PgEventBus not started (CLI process): open a connection just for this NOTIFY.
        start = getattr(bus, "start", None)
        stop = getattr(bus, "stop", None)
        if start is None or stop is None:
            raise
        await start()
        try:
            await bus.publish("catalog_changed", version)
        finally:
            await stop()


class GatewayRegistry:
    def __init__(self, *, store: GatewayStore, settings: GatewaySettings,
                 catalog: Callable[[], CatalogStore], events: Callable[[], EventBus | None],
                 secrets: Callable[[], SecretResolver | None],
                 builtins: Callable[[], list[ToolProvider]],
                 connectors: Callable[[], list[ToolProvider]] | None = None) -> None:
        self.store = store
        self.settings = settings
        self._catalog = catalog
        self._events = events
        self._secrets = secrets
        self._builtins = builtins
        # Connector instances (F7): their state lives in the instance row, owned by the
        # connector lifecycle, so sync never writes upstream state for them.
        self._connectors = connectors or (lambda: [])
        self._remotes: dict[str, RemoteUpstream] = {}
        self._loaded = False
        self._load_lock = asyncio.Lock()
        self._sync_locks: dict[str, asyncio.Lock] = {}
        self._relist_task: asyncio.Task[None] | None = None
        self._watching = False
        self._hooked: set[int] = set()

    # ---- UpstreamRegistry contract
    async def add_remote(self, namespace: str, url: str, headers_secret_refs: dict[str, str],
                         *, effects: dict[str, list[str]] | None = None,
                         secret_slots: dict[str, list[str]] | None = None,
                         long_running: list[str] | None = None, sync: bool = True) -> str:
        await self.load()
        if not NS_RE.match(namespace):
            raise RegistryError("namespace must be 1-12 chars [a-z0-9], starting with a letter")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise RegistryError("url must be http(s)://host[:port]/path")
        if parsed.username or parsed.password:
            raise RegistryError("credentials in the url are not allowed; use --header secrets")
        for key in (effects or {}):
            if key not in EFFECTS:
                raise RegistryError(f"unknown effect {key!r}")
        uid = upstream_id(namespace)
        for p in self.providers():
            if p.namespace == namespace and p.id != uid:
                raise RegistryError(f"namespace {namespace!r} is taken by {p.id}")
        rec = UpstreamRecord(id=uid, ns=namespace, kind="remote", url=url,
                             header_refs=dict(headers_secret_refs),
                             effects={k: list(v) for k, v in (effects or {}).items()},
                             secret_slots={k: list(v) for k, v in (secret_slots or {}).items()},
                             long_running=list(long_running or []))
        await self.store.upsert_upstream(rec)
        old = self._remotes.get(uid)
        if old is not None:
            await old.stop_watch()
        self._remotes[uid] = self._make_remote(rec)
        if self._watching:
            self._start_watch(self._remotes[uid])
        if sync:
            await self.sync(uid)
        return uid

    def providers(self) -> list[ToolProvider]:
        return [*self._builtins(), *self._remotes.values(), *self._connectors()]

    def provider(self, uid: str) -> ToolProvider | None:
        if uid in self._remotes:
            return self._remotes[uid]
        return next((p for p in (*self._builtins(), *self._connectors()) if p.id == uid), None)

    async def health(self) -> list[UpstreamHealth]:
        await self.load()
        out: list[UpstreamHealth] = []
        for p in self._builtins():
            out.append(UpstreamHealth(p.id, p.namespace, p.kind, "ok"))
        for r in self._remotes.values():
            state = {"closed": "ok", "half_open": "degraded", "open": "down"}[r.breaker.state]
            if state == "ok" and r.last_error:
                state = "degraded"
            out.append(UpstreamHealth(r.id, r.namespace, "remote", state,  # type: ignore[arg-type]
                                      tools=r.tool_count, last_error=r.last_error))
        for c in self._connectors():
            state, err = "ok", None
            fn = getattr(c, "health", None)
            if fn is not None:  # connector instances report their lifecycle state
                try:
                    state, err = await fn()
                except Exception as exc:
                    state, err = "down", type(exc).__name__
            out.append(UpstreamHealth(c.id, c.namespace, c.kind, state,  # type: ignore[arg-type]
                                      last_error=err))
        return out

    # ---- loading and sync
    def _make_remote(self, rec: UpstreamRecord) -> RemoteUpstream:
        s = self.settings
        remote = RemoteUpstream(rec, secrets=self._secrets, breaker_failures=s.breaker_failures,
                                breaker_open_s=s.breaker_open_s,
                                header_cache_ttl_s=s.header_cache_ttl_s,
                                connect_timeout_s=s.connect_timeout_s,
                                call_timeout_s=s.hard_timeout_s)
        uid = rec.id

        async def changed() -> None:
            await self.sync(uid)

        remote.on_tools_changed(changed)
        return remote

    async def load(self) -> None:
        """Read upstream rows once (idempotent); settings-declared remotes are upserted."""
        if self._loaded:
            return
        async with self._load_lock:
            if self._loaded:
                return
            for spec in self.settings.remotes:
                await self._upsert_spec(spec)
            for rec in await self.store.upstreams():
                if rec.kind == "remote" and rec.state != "disabled":
                    self._remotes[rec.id] = self._make_remote(rec)
            self._loaded = True

    async def _upsert_spec(self, spec: RemoteSpec) -> None:
        await self.store.upsert_upstream(UpstreamRecord(
            id=upstream_id(spec.ns), ns=spec.ns, kind="remote", url=spec.url,
            header_refs=dict(spec.header_refs), effects=dict(spec.effects),
            secret_slots=dict(spec.secret_slots), long_running=list(spec.long_running)))

    def _lock(self, uid: str) -> asyncio.Lock:
        return self._sync_locks.setdefault(uid, asyncio.Lock())

    async def sync(self, uid: str) -> CatalogDiff:
        """Re-list one upstream into the catalog; publish ``catalog_changed`` on change."""
        provider = self.provider(uid)
        if provider is None:
            raise RegistryError(f"unknown upstream {uid}")
        own_state = provider.kind != "connector"
        async with self._lock(uid):
            try:
                tools = await provider.list_tools()
            except Exception as exc:
                msg = default_scrubber.scrub(f"{type(exc).__name__}: {exc}")[:500]
                if own_state:
                    await self.store.set_upstream_state(uid, "error", msg)
                raise
            if provider.kind == "builtin":
                await self.store.upsert_upstream(UpstreamRecord(
                    id=uid, ns=provider.namespace, kind="builtin"))
            # the provider's kind: guarding (poisoning scan, pinning) is off for builtins only
            diff = await self._catalog().sync_upstream(uid, provider.namespace, tools,
                                                       kind=provider.kind)
            if own_state:
                await self.store.set_upstream_state(uid, "active", None)
        if not diff.is_empty:
            # The real catalog store publishes the event itself (ADR 0016); only stores
            # that do not (test stubs) need the registry to do it.
            if not getattr(self._catalog(), "publishes_catalog_changed", False):
                await publish_catalog_changed(self._events(), diff.version)
            log.info("catalog synced", extra={"fields": {
                "upstream": provider.namespace, "count": len(diff.added) + len(diff.changed)
                + len(diff.gone), "version": diff.version}})
        return diff

    async def sync_all(self) -> dict[str, CatalogDiff | str]:
        await self.load()
        out: dict[str, CatalogDiff | str] = {}
        # connector instances are synced by the connector hub when they change state
        for p in [*self._builtins(), *self._remotes.values()]:
            try:
                out[p.id] = await self.sync(p.id)
            except Exception as exc:
                out[p.id] = default_scrubber.scrub(f"{type(exc).__name__}: {exc}")[:500]
                log.warning("upstream sync failed", extra={"fields": {
                    "upstream": p.namespace, "error_code": type(exc).__name__}})
        return out

    def _start_watch(self, remote: RemoteUpstream) -> None:
        if self.settings.watch_list_changed:
            remote.start_watch()

    def _hook_builtins(self) -> None:
        for p in self._builtins():
            if id(p) in self._hooked:
                continue
            self._hooked.add(id(p))
            uid = p.id

            async def changed(uid: str = uid) -> None:
                await self.sync(uid)

            p.on_tools_changed(changed)

    # ---- lifecycle (web process)
    async def start(self) -> None:
        await self.load()
        self._hook_builtins()
        await self.sync_all()
        self._watching = True
        for r in self._remotes.values():
            self._start_watch(r)
        self._relist_task = asyncio.get_running_loop().create_task(self._relist_loop())

    async def stop(self) -> None:
        self._watching = False
        task, self._relist_task = self._relist_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for r in self._remotes.values():
            await r.stop_watch()

    async def _relist_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.relist_interval_s)
            for uid in list(self._remotes):
                try:
                    await self.sync(uid)
                except Exception:  # noqa: S112 - state already stored, keep looping
                    continue

    def describe(self) -> list[dict[str, Any]]:
        return [{"id": r.id, "ns": r.namespace, "url": r.rec.url,
                 "headers": sorted(r.rec.header_refs), "effects": r.rec.effects,
                 "breaker": r.breaker.state, "last_error": r.last_error}
                for r in self._remotes.values()]
