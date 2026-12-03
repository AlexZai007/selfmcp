"""In-memory fakes for the connector contracts (fix F11). Deterministic and simple; they are
not a spec of WS-C1 trust derivation or WS-C3 lifecycle."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import time
from collections import deque
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.connectors import (
    DEFAULT_EVENT_CAPS,
    ColdStartHint,
    ConnectorEvent,
    ConnectorManifest,
    ConnectorRecord,
    ConnectOutcome,
    EventCaps,
    IngestReport,
    InstanceLimit,
    InstanceRecord,
    SourceOrigin,
    event_types,
    output_slots,
)
from selfmcp_core.contracts.secrets import SecretNotAllowed
from selfmcp_core.contracts.tools import ToolDef, ToolResult, ToolsChangedCallback
from selfmcp_core.contracts.types import (
    AuthKind,
    EgressMode,
    InputChannel,
    InstanceCardinality,
    InstanceState,
    Placement,
    RunMode,
    SourceKind,
    Transport,
    Trust,
)
from selfmcp_core.scrub import Scrubber

if TYPE_CHECKING:
    from selfmcp_core.contracts.dispatch import CallContext

# ------------------------------------------------------------------ manifest


@dataclass(frozen=True)
class FakeSource:
    kind: SourceKind = "local"


@dataclass(frozen=True)
class FakeSecretSlot:
    name: str
    required: bool = True
    output: bool = False


@dataclass(frozen=True)
class FakeAuth:
    kind: AuthKind = "none"


@dataclass(frozen=True)
class FakeRun:
    mode: RunMode = "on_demand"


@dataclass(frozen=True)
class FakeNetwork:
    egress: EgressMode = "none"


@dataclass(frozen=True)
class FakeEvent:
    type: str
    sensitive: bool = False


@dataclass(frozen=True)
class FakeManifest:
    """Satisfies ``ConnectorManifest`` structurally."""

    id: str
    title: str = ""
    description: str = "Test connector."
    version: str = "0.1.0"
    instances: InstanceCardinality = "single"
    source: FakeSource = field(default_factory=FakeSource)
    transport: Transport = "stdio"
    secrets: tuple[FakeSecretSlot, ...] = ()
    auth: tuple[FakeAuth, ...] = (FakeAuth(),)
    run: FakeRun = field(default_factory=FakeRun)
    network: FakeNetwork = field(default_factory=FakeNetwork)
    events: tuple[FakeEvent, ...] = ()
    provides: tuple[str, ...] = ()
    help_hosts: tuple[str, ...] = ()
    placement: Placement = "server"

    def to_json(self) -> dict[str, Any]:
        def conv(o: Any) -> Any:
            if hasattr(o, "__dataclass_fields__"):
                return {k: conv(getattr(o, k)) for k in o.__dataclass_fields__}
            if isinstance(o, tuple):
                return [conv(x) for x in o]
            return o
        out: dict[str, Any] = conv(self)
        out["schema"] = "selfmcp.connector/v1"
        return out

    @property
    def hash(self) -> str:
        return hashlib.sha256(json.dumps(self.to_json(), sort_keys=True).encode()).hexdigest()


def fake_manifest(id: str, *, source: SourceKind = "local", run: RunMode = "on_demand",
                  instances: InstanceCardinality = "single",
                  events: Sequence[str | tuple[str, bool]] = (),
                  secrets: Sequence[str] = (), outputs: Sequence[str] = (),
                  auth: AuthKind = "none", egress: EgressMode = "none",
                  **kw: Any) -> FakeManifest:
    evs = tuple(FakeEvent(e) if isinstance(e, str) else FakeEvent(*e) for e in events)
    slots = tuple(FakeSecretSlot(s) for s in secrets) + tuple(
        FakeSecretSlot(s, required=False, output=True) for s in outputs)
    return FakeManifest(id=id, title=kw.pop("title", id.title()), source=FakeSource(source),
                        run=FakeRun(run), instances=instances, events=evs, secrets=slots,
                        auth=(FakeAuth(auth),), network=FakeNetwork(egress), **kw)


_FAKE_TRUST: dict[str, Trust] = {
    "image": "first_party", "catalog": "curated", "registry": "community",
    "paste": "community", "git": "community", "upload": "user", "ai": "ai",
}


def fake_trust(origin: SourceOrigin) -> Trust:
    """Naive origin -> trust map for tests. The real ``derive_trust`` (WS-C1) also checks
    the image path and the release digest list."""
    return _FAKE_TRUST[origin.kind]


# ------------------------------------------------------------------ provider


class FakeConnectorProvider:
    """A ``ConnectorToolProvider`` with fixed tools; calls echo their arguments."""

    def __init__(self, namespace: str, tools: list[ToolDef], *, connector_id: str,
                 source_kind: SourceKind = "local", trust: Trust = "community",
                 title: str | None = None, provider_id: str | None = None) -> None:
        self.id = provider_id or f"u_{namespace}"
        self.namespace = namespace
        self.kind: Literal["connector"] = "connector"
        self.connector_id = connector_id
        self.source_kind: SourceKind = source_kind
        self.trust: Trust = trust
        self.title = title or namespace
        self._tools = list(tools)
        self._callbacks: list[ToolsChangedCallback] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> list[ToolDef]:
        return list(self._tools)

    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        self.calls.append((name, args))
        if not any(t.name == name for t in self._tools):
            return ToolResult.text(f"unknown tool {name}", is_error=True)
        return ToolResult.text(json.dumps({"tool": name, "args": args}, sort_keys=True),
                               structured={"tool": name, "args": args})

    def on_tools_changed(self, cb: ToolsChangedCallback) -> None:
        self._callbacks.append(cb)


# ------------------------------------------------------------------ registry


class FakeConnectorRegistry:
    """``ConnectorRegistry`` in memory: one connector per manifest id, instances by ns."""

    def __init__(self) -> None:
        self.connectors: dict[str, ConnectorRecord] = {}
        self.manifests: dict[str, ConnectorManifest] = {}
        self.instances_by_id: dict[str, InstanceRecord] = {}
        self.removed: list[str] = []

    async def install(self, manifest: ConnectorManifest, *, origin: SourceOrigin,
                      namespace: str | None = None,
                      config: Mapping[str, Any] | None = None) -> InstanceRecord:
        mhash = hashlib.sha256(manifest.id.encode() + manifest.version.encode()).hexdigest()
        self.connectors[manifest.id] = ConnectorRecord(
            id=manifest.id, trust=fake_trust(origin), source_kind=manifest.source.kind,
            manifest_hash=mhash, artifact_digest=origin.digest)
        self.manifests[manifest.id] = manifest
        return await self.add_instance(manifest.id, namespace=namespace or manifest.id[:12],
                                       config=config)

    async def add_instance(self, connector_id: str, *, namespace: str,
                           title: str | None = None,
                           config: Mapping[str, Any] | None = None) -> InstanceRecord:
        conn = self.connectors[connector_id]
        manifest = self.manifests[connector_id]
        existing = [i for i in self.instances_by_id.values()
                    if i.connector_id == connector_id and i.state != "removed"]
        if manifest.instances == "single" and existing:
            raise InstanceLimit(f"{connector_id} allows one instance")
        if any(i.ns == namespace for i in self.instances_by_id.values()):
            raise ValueError(f"namespace {namespace} is taken")
        needs = any(s.required and not s.output for s in manifest.secrets)
        state: InstanceState = "needs_config" if needs else "ready"
        inst = InstanceRecord(id=f"u_{namespace}", connector_id=connector_id, ns=namespace,
                              title=title or manifest.title or namespace, state=state,
                              trust=conn.trust, config=dict(config or {}))
        self.instances_by_id[inst.id] = inst
        return inst

    async def connector(self, connector_id: str) -> ConnectorRecord | None:
        return self.connectors.get(connector_id)

    async def instance(self, instance_id: str) -> InstanceRecord | None:
        return self.instances_by_id.get(instance_id)

    async def instances(self, *, connector_id: str | None = None) -> Sequence[InstanceRecord]:
        return [i for i in self.instances_by_id.values()
                if connector_id is None or i.connector_id == connector_id]

    async def set_state(self, instance_id: str, state: InstanceState, *,
                        reason: str | None = None) -> InstanceRecord:
        inst = replace(self.instances_by_id[instance_id], state=state, last_error=reason)
        self.instances_by_id[instance_id] = inst
        return inst

    async def remove(self, instance_id: str) -> None:
        await self.set_state(instance_id, "removed")
        self.removed.append(instance_id)

    def manifest_for(self, instance_id: str) -> ConnectorManifest:
        return self.manifests[self.instances_by_id[instance_id].connector_id]


# ------------------------------------------------------------------ secret outputs


class DictSecretSink:
    """``SecretSink`` in memory. Owner items (``owner_items``) are never written; output
    writes go only to items this sink created for (instance, declared output slot)."""

    def __init__(self, registry: FakeConnectorRegistry | None = None, *,
                 declared: Mapping[str, Sequence[str]] | None = None,
                 scrubber: Scrubber | None = None) -> None:
        self.registry = registry
        self.declared = {k: frozenset(v) for k, v in (declared or {}).items()}
        self.scrubber = scrubber
        self.items: dict[str, str] = {}  # item ref -> value
        self.created: dict[tuple[str, str], str] = {}  # (upstream, slot) -> item ref
        self.owner_items: dict[str, str] = {}
        self.trash: list[str] = []

    def _slots(self, upstream_id: str) -> frozenset[str]:
        if upstream_id in self.declared:
            return self.declared[upstream_id]
        if self.registry is not None and upstream_id in self.registry.instances_by_id:
            return output_slots(self.registry.manifest_for(upstream_id))
        return frozenset()

    async def write_output(self, upstream_id: str, slot: str, value: str) -> str:
        if slot not in self._slots(upstream_id):
            raise SecretNotAllowed(f"{slot} is not an output slot of {upstream_id}")
        if self.scrubber is not None:
            self.scrubber.add_secret(value)
        ref = self.created.setdefault((upstream_id, slot), f"svc/{upstream_id}/{slot}")
        self.items[ref] = value
        return ref

    async def unbind(self, upstream_id: str) -> int:
        keys = [k for k in self.created if k[0] == upstream_id]
        for k in keys:
            self.trash.append(self.created.pop(k))
        return len(keys)


# ------------------------------------------------------------------ events

_seq = itertools.count()


def _event_id() -> str:
    return f"ev_{time.time_ns():020d}_{next(_seq):06d}"


class FakeConnectorEvents:
    """``ConnectorEvents`` in memory: checks declared types, size and the row/byte caps
    (drop oldest). Rate limiting is left to the real collector."""

    def __init__(self, registry: FakeConnectorRegistry | None = None, *,
                 declared: Mapping[str, Sequence[str]] | None = None,
                 caps: EventCaps = DEFAULT_EVENT_CAPS) -> None:
        self.registry = registry
        self.declared = {k: frozenset(v) for k, v in (declared or {}).items()}
        self.caps = caps
        self.store: dict[str, deque[tuple[ConnectorEvent, int]]] = {}
        self.cap_hits: dict[str, int] = {}
        self.degraded: set[str] = set()
        self._subs: list[asyncio.Queue[ConnectorEvent]] = []

    def _types(self, upstream_id: str) -> tuple[frozenset[str], frozenset[str]]:
        if upstream_id in self.declared:
            return self.declared[upstream_id], frozenset()
        if self.registry is not None and upstream_id in self.registry.instances_by_id:
            m = self.registry.manifest_for(upstream_id)
            return event_types(m), frozenset(e.type for e in m.events if e.sensitive)
        return frozenset(), frozenset()

    async def ingest(self, upstream_id: str,
                     raw: Sequence[Mapping[str, Any]]) -> IngestReport:
        allowed, sensitive = self._types(upstream_id)
        rejected: dict[str, int] = {}
        accepted = dropped = 0
        q = self.store.setdefault(upstream_id, deque())
        for item in raw:
            typ, data = item.get("type"), item.get("data", {})
            if upstream_id in self.degraded:
                reason = "degraded"
            elif not isinstance(typ, str) or typ not in allowed:
                reason = "undeclared_type"
            elif not isinstance(data, Mapping):
                reason = "bad_data"
            else:
                reason = ""
            size = len(json.dumps(data, default=str)) if not reason else 0
            if not reason and size > self.caps.event_max_bytes:
                reason = "too_large"
            if reason:
                rejected[reason] = rejected.get(reason, 0) + 1
                continue
            assert isinstance(typ, str) and isinstance(data, Mapping)
            ev = ConnectorEvent(id=_event_id(), upstream_id=upstream_id, type=typ,
                                ts=datetime.now(UTC), data=dict(data),
                                sensitive=typ in sensitive)
            q.append((ev, size))
            accepted += 1
            hit = False
            while len(q) > self.caps.max_rows or sum(s for _, s in q) > self.caps.max_bytes:
                q.popleft()
                dropped += 1
                hit = True
            if hit:
                self.cap_hits[upstream_id] = self.cap_hits.get(upstream_id, 0) + 1
                if self.cap_hits[upstream_id] >= self.caps.degrade_cap_hits_per_hour:
                    self.degraded.add(upstream_id)
            for sub in self._subs:
                sub.put_nowait(ev)
        return IngestReport(accepted=accepted, rejected=rejected, dropped_oldest=dropped,
                            degraded=upstream_id in self.degraded)

    async def recent(self, *, type: str | None = None, since: datetime | None = None,
                     limit: int = 50,
                     upstream_id: str | None = None) -> Sequence[ConnectorEvent]:
        evs = [e for uid, q in self.store.items() for e, _ in q
               if (upstream_id is None or uid == upstream_id)
               and (type is None or e.type == type) and (since is None or e.ts >= since)]
        evs.sort(key=lambda e: e.id, reverse=True)
        return evs[:limit]

    async def subscribe(self) -> AsyncIterator[ConnectorEvent]:
        q: asyncio.Queue[ConnectorEvent] = asyncio.Queue()
        self._subs.append(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subs.remove(q)

    def rows(self, upstream_id: str) -> int:
        return len(self.store.get(upstream_id, ()))


class FakeConnectService:
    """``ConnectService`` + ``ColdStartHintSource``: records calls, returns a fixed outcome.
    The fake never echoes the pasted text back (the real service must not either)."""

    def __init__(self, outcome: ConnectOutcome | None = None,
                 hints: Sequence[ColdStartHint] = ()) -> None:
        self.outcome = outcome or ConnectOutcome("review", "Draft ready for the owner.",
                                                 link="/connect/review/d_1")
        self.hints = list(hints)
        self.calls: list[tuple[str, str, InputChannel]] = []

    async def connect(self, text: str, *, principal: Principal, reason: str | None,
                      channel: InputChannel) -> ConnectOutcome:
        self.calls.append((text, principal.principal_id, channel))
        return self.outcome

    async def cold_start_hints(self) -> Sequence[ColdStartHint]:
        return list(self.hints)


if TYPE_CHECKING:  # static conformance checks (mypy skips tests/)
    from selfmcp_core.contracts.connectors import (
        ColdStartHintSource,
        ConnectorEvents,
        ConnectorRegistry,
        ConnectService,
        SecretSink,
    )
    from selfmcp_core.contracts.tools import ConnectorToolProvider

    _m: ConnectorManifest = FakeManifest(id="x")
    _r: ConnectorRegistry = FakeConnectorRegistry()
    _s: SecretSink = DictSecretSink()
    _e: ConnectorEvents = FakeConnectorEvents()
    _p: ConnectorToolProvider = FakeConnectorProvider("x", [], connector_id="x")
    _c: ConnectService = FakeConnectService()
    _h: ColdStartHintSource = FakeConnectService()
