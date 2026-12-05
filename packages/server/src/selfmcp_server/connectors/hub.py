"""Connector instances served through the gateway (F7; ARCH §4.2a, §4.10; ADR 0032).

``ConnectorHub`` keeps one ``ConnectorInstanceProvider`` per instance, built over its
transport: ``RunnerTools`` (bridge socket) for package sources, ``RemoteUpstream`` for
``source.kind: remote``. The gateway reads ``providers()`` on every lookup. Installs and
setup can happen in another process (CLI), so the web process re-reads the instance rows
every few seconds and re-lists an instance into the catalog when its state, manifest or
artifact changed.

``add_remote`` is the M1 ``upstream add-remote`` command as an alias: it builds a remote
manifest and installs it like any other connector (owner channel).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from selfmcp_core.contracts.connectors import (
    ConnectorError,
    ConnectorRecord,
    InstanceRecord,
    SourceOrigin,
)
from selfmcp_core.contracts.secrets import SecretNotFound
from selfmcp_core.contracts.tools import ToolProvider
from selfmcp_server.connectors.provider import ConnectorInstanceProvider
from selfmcp_server.connectors.registry import (
    ConnectorService,
    ReviewChoices,
    effective_config,
)
from selfmcp_server.connectors.remote_net import PinnedTransport, check_remote_url
from selfmcp_server.connectors.runner import RunnerOrchestrator, RunnerTools

log = logging.getLogger(__name__)

Sync = Callable[[str], Awaitable[Any]]
TEMPLATE = re.compile(r"\{config\.([A-Za-z_][A-Za-z0-9_]*)\}")


class _SlotResolver:
    """``SecretResolver`` for a remote instance's header slots: ``ref`` is the slot name,
    the value is the item bound to that slot of *this* instance (plus the slot prefix)."""

    def __init__(self, secrets: Any, prefixes: Mapping[str, str]) -> None:
        self.secrets = secrets
        self.prefixes = dict(prefixes)

    async def resolve(self, ref: str, *, upstream_id: str, slot: str) -> str:
        if self.secrets is None:
            raise SecretNotFound(ref)
        try:
            value = await self.secrets.resolve(upstream_id, ref)
        except Exception as exc:
            raise SecretNotFound(f"{upstream_id}/{ref}") from exc
        return self.prefixes.get(ref, "") + str(value)


def remote_transport(inst: InstanceRecord, conn: ConnectorRecord, secrets: Any, *,
                     pinned: Callable[[], Any] | None = None) -> ToolProvider:
    """``pinned`` builds the SSRF-guarded transport (default ``PinnedTransport``); the
    filled URL is checked here too, because the manifest parser only saw the template."""
    from selfmcp_server.gateway.store import UpstreamRecord
    from selfmcp_server.gateway.upstream_remote import RemoteUpstream

    mj = conn.manifest_json
    src = mj.get("source") or {}
    cfg = effective_config(mj, inst.config)

    def fill(text: str) -> str:
        out = TEMPLATE.sub(lambda m: str(cfg.get(m.group(1), "")), text)
        if "{" in out:
            raise ConnectorError("remote url or header has an unfilled template")
        return out

    header_refs: dict[str, str] = {}
    prefixes: dict[str, str] = {}
    for s in mj.get("secrets") or []:
        if isinstance(s, Mapping) and s.get("inject") == "header" and s.get("header"):
            header_refs[str(s["header"])] = str(s["name"])
            prefixes[str(s["name"])] = str(s.get("prefix") or "")
    url = fill(str(src["url"]))
    check_remote_url(url)
    rec = UpstreamRecord(id=inst.id, ns=inst.ns, kind="remote", url=url,
                         header_refs=header_refs)
    resolver = _SlotResolver(secrets, prefixes)
    remote = RemoteUpstream(rec, secrets=lambda: resolver,  # type: ignore[arg-type]
                            transport=pinned or PinnedTransport)
    plain = {str(k): fill(str(v)) for k, v in (src.get("headers") or {}).items()}
    if plain:
        orig = remote._headers

        async def headers() -> dict[str, str]:
            return {**plain, **await orig()}

        remote._headers = headers  # type: ignore[method-assign]
    return remote


class ConnectorHub:
    def __init__(self, registry: ConnectorService, *, base_url: str,
                 runner: RunnerOrchestrator | None, secrets: Any,
                 sync: Sync | None = None, interval_s: float = 3.0,
                 pinned: Callable[[], Any] | None = None) -> None:
        self.registry = registry
        self.base_url = base_url
        self.runner = runner
        self.secrets = secrets
        self.sync = sync
        self.interval_s = interval_s
        self.pinned = pinned  # tests: a PinnedTransport with a fake resolver
        # -> the gateway's ElicitRelay (upstream questions -> Inbox, ADR 0036); set by
        # ``register``. None = upstreams cannot ask (CLI runs, tests without a gateway).
        self.relay: Callable[[], Any] | None = None
        self._providers: dict[str, ConnectorInstanceProvider] = {}
        self._built: dict[str, str] = {}  # instance id -> config/manifest the provider has
        self._gone: set[str] = set()  # removed instances whose provider was dropped
        self.sync_errors: dict[str, str] = {}  # last failed tool listing per instance
        self._seen: dict[str, tuple[str, str, str | None]] = {}
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    def _relay(self) -> Any:
        return self.relay() if self.relay is not None else None

    def providers(self) -> list[ToolProvider]:
        return list(self._providers.values())

    @property
    def started(self) -> bool:
        """The reconcile loop runs in this process (the app, not a CLI run)."""
        return self._task is not None

    def built_ids(self) -> set[str]:
        return set(self._providers)

    def _transport(self, inst: InstanceRecord, conn: ConnectorRecord) -> ToolProvider | None:
        if conn.source_kind == "remote":
            return remote_transport(inst, conn, self.secrets, pinned=self.pinned)
        if self.runner is None:
            return None
        reg = self.registry

        async def key() -> str:
            c = await reg.connector(conn.id)
            return f"{c.artifact_digest}/{c.manifest_hash}" if c else ""

        return RunnerTools(self.runner, inst.id, inst.ns, key)

    async def reconcile(self) -> list[str]:
        """Build providers for new instances, rebuild them when the config or manifest
        changed (a remote URL and headers are filled at build time), drop providers of
        removed instances, and re-list changed ones. Returns synced ids."""
        changed: list[str] = []
        async with self._lock:
            live: set[str] = set()
            for inst in await self.registry.instances():
                conn = await self.registry.connector(inst.connector_id)
                if conn is None:
                    continue
                sig = (inst.state, conn.manifest_hash, conn.artifact_digest)
                if inst.state == "removed":
                    if inst.id in self._gone:
                        continue
                    if self._seen.get(inst.id) == sig:  # removal already synced
                        self._drop(inst.id)
                        self._gone.add(inst.id)
                        continue
                live.add(inst.id)
                if self.registry.never_installed(conn):  # nothing to start (ADR 0095)
                    if inst.id in self._providers:
                        self._drop(inst.id)
                    continue
                built = json.dumps([conn.manifest_hash, inst.config], sort_keys=True,
                                   default=str)
                if inst.id not in self._providers or self._built.get(inst.id) != built:
                    try:
                        inner = self._transport(inst, conn)
                    except ConnectorError as exc:
                        self._drop(inst.id)
                        log.warning("connector transport not built", extra={"fields": {
                            "upstream": inst.id, "error_code": type(exc).__name__}})
                        continue
                    if inner is None:
                        continue
                    if inst.id in self._providers:
                        self._seen.pop(inst.id, None)  # rebuilt: list it again
                    self._providers[inst.id] = ConnectorInstanceProvider(
                        self.registry, inst, conn, inner, base_url=self.base_url,
                        relay=self._relay)
                    self._built[inst.id] = built
                if self._seen.get(inst.id) != sig:
                    self._seen[inst.id] = sig
                    changed.append(inst.id)
            for gone in set(self._providers) - live:
                self._drop(gone)
        for iid in changed:
            await self._sync(iid)
        return changed

    def _drop(self, iid: str) -> None:
        self._providers.pop(iid, None)
        self._built.pop(iid, None)
        self._seen.pop(iid, None)

    async def _sync(self, iid: str) -> None:
        if self.sync is None:
            self._seen.pop(iid, None)  # not wired yet (CLI, startup): list it later
            return
        try:
            await self.sync(iid)
            self.sync_errors.pop(iid, None)
            if iid in self._providers:
                self._providers[iid].sync_error = None
        except Exception as exc:
            self._seen.pop(iid, None)  # try again on the next pass
            # status/connect say why it lists no tools (ADR 0095); scrubbed upstream
            self.sync_errors[iid] = f"{type(exc).__name__}: {exc}"[:300]
            if iid in self._providers:
                self._providers[iid].sync_error = self.sync_errors[iid]
            log.warning("connector catalog sync failed", extra={"fields": {
                "upstream": iid, "error_code": type(exc).__name__}})

    async def connector_changed(self, connector_id: str) -> None:
        """``ConnectorService`` callback (same process): re-list that connector's instances."""
        for inst in await self.registry.instances(connector_id=connector_id):
            self._seen.pop(inst.id, None)
        await self.reconcile()

    async def run(self) -> None:
        while True:
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("connector hub reconcile failed", extra={"fields": {
                    "error_code": type(exc).__name__}})
            await asyncio.sleep(self.interval_s)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self.run(),
                                                                name="connector-hub")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


# ------------------------------------------------------------------ add-remote alias

HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def remote_manifest(ns: str, url: str, headers: Sequence[str], *,
                    effects: Mapping[str, list[str]] | None = None,
                    secret_slots: Mapping[str, list[str]] | None = None,
                    long_running: Sequence[str] = ()) -> dict[str, Any]:
    """The manifest ``upstream add-remote`` stands for: a remote source, one required
    header slot per ``--header``, the owner's effect globs and hints."""
    secrets = []
    for i, h in enumerate(headers):
        if not HEADER_RE.match(h):
            raise ConnectorError(f"bad header name {h!r}")
        secrets.append({"name": f"header_{i + 1}", "label": f"{h} header", "inject": "header",
                        "header": h, "required": True})
    hints: dict[str, dict[str, Any]] = {}
    for tool in long_running:
        hints.setdefault(tool, {})["long_running"] = True
    for tool, ptrs in (secret_slots or {}).items():
        hints.setdefault(tool, {})["secret_args"] = list(ptrs)
    m: dict[str, Any] = {
        "schema": "selfmcp.connector/v1", "id": f"remote-{ns.replace('_', '-')}",
        "title": ns, "description": "Remote MCP server added with upstream add-remote.",
        "version": "0.0.0", "instances": "single",
        "source": {"kind": "remote", "url": url}, "transport": "streamable-http",
        "auth": [{"kind": "api_key"}] if secrets else [{"kind": "none"}],
        "placement": "server"}
    if secrets:
        m["secrets"] = secrets
    if effects:
        m["effects"] = {k: list(v) for k, v in effects.items() if v}
    if hints:
        m["tool_hints"] = hints
    return m


async def add_remote(registry: ConnectorService, secrets: Any, parse: Callable[[Any], Any],
                     ns: str, url: str, header_values: Mapping[str, str], *,
                     effects: Mapping[str, list[str]] | None = None,
                     secret_slots: Mapping[str, list[str]] | None = None,
                     long_running: Sequence[str] = ()) -> InstanceRecord:
    """Install a remote MCP server as a connector instance (owner channel). Header values
    become owner items bound to the instance's header slots, never manifest text."""
    names = list(header_values)
    mj = remote_manifest(ns, url, names, effects=effects, secret_slots=secret_slots,
                         long_running=long_running)
    manifest = parse(mj)
    inst = await registry.install(
        manifest, origin=SourceOrigin(kind="paste", channel="owner"), namespace=ns,
        review=ReviewChoices(accept_effects=bool(effects),
                             enable_hints=bool(long_running or secret_slots)))
    if names:
        if secrets is None:
            raise ConnectorError("no secret store for header values")
        for i, name in enumerate(names):
            await secrets.bind_input(inst.id, f"header_{i + 1}", header_values[name])
        inst = await registry.mark_configured(inst.id)
    return inst

