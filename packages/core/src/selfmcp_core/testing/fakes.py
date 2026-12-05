"""In-memory fakes of every contract (PLAN M1 Interfaces).

Each workstream codes against these until the real implementation lands. They are
deliberately simple and deterministic; they are not a spec of ranking or tiering.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from selfmcp_core.contracts import (
    Approval,
    CallContext,
    CallOutcome,
    CallRecord,
    CallStatus,
    CatalogDiff,
    CatalogEntry,
    ClientFamily,
    Draft,
    Mode,
    PinChange,
    Principal,
    Resolution,
    SearchHit,
    SecretNotAllowed,
    SecretNotFound,
    ToolDef,
    ToolProvider,
    ToolResult,
    ToolView,
    UpstreamHealth,
    VaultLocked,
)
from selfmcp_core.contracts.auth import guest_principal_id
from selfmcp_core.contracts.devices import DeviceView
from selfmcp_core.contracts.dispatch import Tier, Via
from selfmcp_core.contracts.tools import ToolsChangedCallback
from selfmcp_core.contracts.types import AnyProviderKind, PrincipalKind
from selfmcp_core.events import LocalEventBus
from selfmcp_core.ids import draft_id as new_draft_id
from selfmcp_core.ids import job_id as new_job_id
from selfmcp_core.scrub import Scrubber
from selfmcp_core.testing.connector_fakes import (
    DictSecretSink,
    FakeConnectorEvents,
    FakeConnectorProvider,
    FakeConnectorRegistry,
    FakeManifest,
    fake_manifest,
    fake_trust,
)
from selfmcp_core.testing.device_fakes import (
    FakeApplicability,
    FakeDeviceRegistry,
    clean_facts,
    device_view,
)
from selfmcp_core.testing.m3_fakes import (
    FakeApprovals,
    FakeAuthenticator,
    FakeInbox,
    FakePanelSessions,
    FakeTaint,
    FakeVault,
    fake_totp,
)
from selfmcp_core.testing.m4_fakes import (
    ApprovalRequired,
    FakeAnnotations,
    FakeCuratedCatalog,
    FakeEffectsReview,
    FakeEmbedder,
    FakeFileStore,
    FakeImageBuilder,
    FakePreReceive,
    FakeProfileStore,
    FakeRegistrySnapshots,
    FakeRegistrySource,
    FakeSandbox,
    FakeScaffold,
    FakeSkillStore,
    FakeTagger,
    curated_entry,
)

SERVICE_TOOLS = ("overview", "search_tools", "get_tool", "call_tool", "connect", "status",
                 "get_skill")


# ------------------------------------------------------------------ factories

def principal(
    *,
    family: ClientFamily = "claude-code",
    mode: Mode = "compact",
    label: str = "test-client",
    scopes: frozenset[str] = frozenset({"mcp"}),
    token_kind: Literal["static", "oauth"] = "static",
    eval_run_id: str | None = None,
    connection_id: uuid.UUID | None = None,
    device_id: uuid.UUID | None = None,
    kind: PrincipalKind = "owner",
    guest_id: uuid.UUID | None = None,
    client_verified: bool = False,
    space_id: uuid.UUID | None = None,
    link_id: uuid.UUID | None = None,
    upstream_modes: tuple[tuple[str, str], ...] = (),
) -> Principal:
    """Owner by default. ``kind="guest"`` builds ``guest:<guest_id or random uuid>`` with a
    space and link id (ADR 0020 #33: guest cases run against fakes from M2a)."""
    pid = "owner"
    if kind == "guest":
        pid = guest_principal_id(guest_id or uuid.uuid4())
        space_id = space_id or uuid.uuid4()
        link_id = link_id or uuid.uuid4()
    return Principal(
        connection_id=connection_id or uuid.uuid4(),
        client_family=family,
        client_label=label,
        mode=mode,
        scopes=scopes,
        token_kind=token_kind,
        eval_run_id=eval_run_id,
        device_id=device_id,
        kind=kind,
        principal_id=pid,
        client_verified=client_verified,
        space_id=space_id,
        link_id=link_id,
        upstream_modes=upstream_modes,
    )


def guest(*, scopes: frozenset[str] = frozenset({"notes:read"}), **kw: Any) -> Principal:
    """Shorthand for ``principal(kind="guest", family="other", ...)``."""
    kw.setdefault("family", "other")
    kw.setdefault("label", "guest-agent")
    return principal(kind="guest", scopes=scopes, **kw)


def call_context(
    p: Principal | None = None,
    *,
    call_id: str = "c_test",
    protocol_version: str = "2026-07-28",
    via: Via = "call_tool",
    tier: Tier = "catalog",
    device: DeviceView | None = None,
) -> CallContext:
    p = p or principal(device_id=device.id if device is not None else None)
    if device is not None and p.device_id != device.id:
        raise ValueError("device snapshot must belong to the principal's device_id")
    return CallContext(principal=p, call_id=call_id, protocol_version=protocol_version,
                       via=via, tier=tier, device=device)


def tool_def(name: str, description: str = "", *, effect: Any = "read",
             schema: dict[str, Any] | None = None, **kw: Any) -> ToolDef:
    return ToolDef(name=name, description=description or f"{name} tool",
                   input_schema=schema or {"type": "object", "properties": {}},
                   effect=effect, **kw)


def def_hash(t: ToolDef) -> str:
    doc = {"name": t.name, "description": t.description, "schema": t.input_schema,
           "annotations": t.annotations}
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


# ------------------------------------------------------------------ tool provider

class StaticToolProvider:
    """A ``ToolProvider`` with fixed tools and per-tool async handlers."""

    def __init__(self, namespace: str, tools: list[ToolDef], *,
                 handlers: dict[str, Callable[..., Awaitable[ToolResult]]] | None = None,
                 kind: AnyProviderKind = "builtin",
                 provider_id: str | None = None) -> None:
        self.id = provider_id or f"u_{namespace}"
        self.namespace = namespace
        self.kind = kind
        self._tools = list(tools)
        self._handlers = dict(handlers or {})
        self._callbacks: list[ToolsChangedCallback] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> list[ToolDef]:
        return list(self._tools)

    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        self.calls.append((name, args))
        if name in self._handlers:
            return await self._handlers[name](args, ctx)
        if not any(t.name == name for t in self._tools):
            return ToolResult.text(f"unknown tool {name}", is_error=True)
        return ToolResult.text(json.dumps({"tool": name, "args": args}, sort_keys=True),
                               structured={"tool": name, "args": args})

    def on_tools_changed(self, cb: ToolsChangedCallback) -> None:
        self._callbacks.append(cb)

    async def set_tools(self, tools: list[ToolDef]) -> None:
        self._tools = list(tools)
        for cb in self._callbacks:
            await cb()


# ------------------------------------------------------------------ catalog

_WORD = re.compile(r"[\w]+", re.UNICODE)


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text.replace("__", " ").replace("_", " "))}


class FakeCatalogStore:
    def __init__(self, events: LocalEventBus | None = None) -> None:
        self.entries: dict[str, CatalogEntry] = {}
        self._next_id = 1
        self._version = 0
        self.events = events

    async def _bump(self) -> int:
        self._version += 1
        if self.events is not None:
            await self.events.publish("catalog_changed", self._version)
        return self._version

    def add_entry(self, namespace: str, tool: ToolDef, *, upstream_id: str | None = None,
                  pinned: bool = False, tags_en: list[str] | None = None,
                  tags_ru: list[str] | None = None) -> CatalogEntry:
        """Synchronous test helper; does not bump the version."""
        exposed = f"{namespace}__{tool.name}"
        entry = CatalogEntry(
            id=self._next_id, upstream_id=upstream_id or f"u_{namespace}",
            namespace=namespace, name=tool.name, exposed_name=exposed,
            description=tool.description, purpose_line=tool.description[:80],
            input_schema=tool.input_schema, effect=tool.effect or "send",
            tags_en=tags_en or [], tags_ru=tags_ru or [], status="active",
            def_hash=def_hash(tool), pinned_manual=pinned, pinned_auto=False,
            long_running=tool.long_running, secret_slots=list(tool.secret_slots),
            sensitive_output=tool.sensitive_output)
        self._next_id += 1
        self.entries[exposed] = entry
        return entry

    async def sync_upstream(self, upstream_id: str, namespace: str,
                            tools: list[ToolDef], *, kind: str | None = None
                            ) -> CatalogDiff:
        diff = CatalogDiff(upstream_id=upstream_id)
        seen: set[str] = set()
        for t in tools:
            exposed = f"{namespace}__{t.name}"
            seen.add(exposed)
            old = self.entries.get(exposed)
            if old is None or old.status == "gone":
                self.add_entry(namespace, t, upstream_id=upstream_id)
                diff.added.append(exposed)
            elif old.def_hash != def_hash(t):
                new = self.add_entry(namespace, t, upstream_id=upstream_id)
                self.entries[exposed] = replace(new, id=old.id,
                                                pinned_manual=old.pinned_manual)
                diff.changed.append(exposed)
            else:
                diff.unchanged += 1
        for exposed, e in self.entries.items():
            if e.upstream_id == upstream_id and exposed not in seen and e.status != "gone":
                e.status = "gone"
                diff.gone.append(exposed)
        diff.version = await self._bump() if not diff.is_empty else self._version
        return diff

    async def get(self, exposed_name: str) -> CatalogEntry | None:
        e = self.entries.get(exposed_name)
        return e if e is not None and e.status == "active" else None

    async def resolve(self, raw_name: str, *, principal: Principal | None = None
                      ) -> Resolution:
        active = await self.active()
        exact = {e.exposed_name: e for e in active}
        if raw_name in exact:
            return Resolution(exact[raw_name], "exact", [])
        if principal is not None:  # repairs only over what the principal may see
            allow = principal.upstream_allow
            active = [e for e in active if not e.name.startswith("__") and (
                allow is None or e.upstream_id in allow or e.namespace in allow)]
        by_exposed = {e.exposed_name: e for e in active}
        native = [e for e in active if e.name == raw_name]
        if len(native) == 1:
            return Resolution(native[0], "native", [])
        suffix = [e for e in active
                  if raw_name.endswith("__" + e.exposed_name) or e.exposed_name.endswith(raw_name)]
        if len(suffix) == 1:
            return Resolution(suffix[0], "suffix", [])
        close = difflib.get_close_matches(raw_name, list(by_exposed), n=3, cutoff=0.75)
        if len(close) == 1:
            return Resolution(by_exposed[close[0]], "fuzzy", [])
        cands = [by_exposed[c] for c in close] or native or suffix
        return Resolution(None, "none", cands)

    async def search(self, query: str, *, upstream: str | None = None, limit: int = 8,
                     principal: Principal | None = None) -> list[SearchHit]:
        q = _words(query)
        hits: list[SearchHit] = []
        for e in await self.active():
            if upstream and upstream not in (e.upstream_id, e.namespace):
                continue
            doc = _words(" ".join([e.exposed_name, e.description, *e.tags_en, *e.tags_ru]))
            score = len(q & doc) / max(len(q), 1)
            if score > 0:
                direct = e.pinned_manual or e.pinned_auto or (
                    principal is not None and principal.mode == "full")
                hits.append(SearchHit(e, score, None, direct))
        hits.sort(key=lambda h: (-h.score, h.entry.exposed_name))
        hits = hits[:limit]
        for h in hits[:3]:
            h.schema_inline = json.dumps(h.entry.input_schema, sort_keys=True)
        return hits

    async def active(self) -> list[CatalogEntry]:
        return sorted((e for e in self.entries.values() if e.status == "active"),
                      key=lambda e: e.exposed_name)

    async def capability_map(self) -> str:
        per_ns: dict[str, list[CatalogEntry]] = {}
        for e in await self.active():
            per_ns.setdefault(e.namespace, []).append(e)
        lines = []
        for ns in sorted(per_ns):
            tags = sorted({t for e in per_ns[ns] for t in e.tags_en})[:6]
            lines.append(f"{ns} — {', '.join(tags) or 'tools'} ({len(per_ns[ns])} tools)")
        return "\n".join(lines)[:1000]

    async def version(self) -> int:
        return self._version


# ------------------------------------------------------------------ tiering

class FakeTiering:
    """Service tools + pinned entries (compact) or + all active up to 80 (full)."""

    FULL_CAP = 80

    def __init__(self, catalog: FakeCatalogStore, instructions: str = "SelfMCP test hub.") -> None:
        self.catalog = catalog
        self.instructions = instructions

    async def view(self, principal: Principal) -> ToolView:
        tools: list[dict[str, Any]] = [
            {"name": n, "description": f"SelfMCP (owner's hub): {n}",
             "inputSchema": {"type": "object"}} for n in SERVICE_TOOLS]
        active = await self.catalog.active()
        pinned = [e for e in active if e.pinned_manual or e.pinned_auto]
        rest = [e for e in active if e not in pinned]
        chosen = pinned + (rest if principal.mode == "full" else [])
        if principal.mode == "full":
            chosen = chosen[: self.FULL_CAP]
        tools += [{"name": e.exposed_name, "description": e.description,
                   "inputSchema": e.input_schema} for e in chosen]
        return ToolView(tools=tools, instructions=self.instructions,
                        version=await self.catalog.version())

    async def recompute_pins(self, now: datetime) -> PinChange:
        return PinChange(version=await self.catalog.version())


# ------------------------------------------------------------------ dispatch

Handler = Callable[[dict[str, Any], CallContext], Awaitable[ToolResult]]


class FakeDispatcher:
    """Routes to providers by namespace; send-effect goes to the outbox if one is given."""

    def __init__(self, catalog: FakeCatalogStore | None = None, *,
                 providers: list[ToolProvider] | None = None,
                 handlers: dict[str, Handler] | None = None,
                 outbox: AutoOutbox | None = None) -> None:
        self.catalog = catalog or FakeCatalogStore()
        self.providers = {p.namespace: p for p in providers or []}
        self.handlers = dict(handlers or {})
        self.outbox = outbox
        self.calls: list[tuple[str, dict[str, Any], CallContext]] = []
        self.jobs: dict[str, CallOutcome] = {}

    async def dispatch(self, exposed_name: str, args: dict[str, Any],
                       ctx: CallContext) -> CallOutcome:
        self.calls.append((exposed_name, args, ctx))
        if exposed_name in self.handlers:
            res = await self.handlers[exposed_name](args, ctx)
            return CallOutcome(res, "error" if res.is_error else "ok", exposed_name, None)
        entry = await self.catalog.get(exposed_name)
        if entry is None:
            resolution = await self.catalog.resolve(exposed_name)
            entry = resolution.entry
            if entry is None:
                names = [c.exposed_name for c in resolution.candidates]
                return CallOutcome(
                    ToolResult.text(f"Unknown tool {exposed_name}. Candidates: {names}",
                                    structured={"error": "unknown_tool", "candidates": names},
                                    is_error=True),
                    "hallucinated", exposed_name, None)
        if entry.effect == "send" and self.outbox is not None:
            d = await self.outbox.create_draft(entry, args, ctx)
            return CallOutcome(
                ToolResult.text("NOT SENT YET. Draft awaits owner approval.",
                                structured={"status": "pending_confirmation", "draft_id": d.id}),
                "pending_confirmation", entry.exposed_name, entry.upstream_id, draft_id=d.id)
        provider = self.providers.get(entry.namespace)
        if provider is None:
            return CallOutcome(ToolResult.text("upstream not connected", is_error=True),
                               "error", entry.exposed_name, entry.upstream_id)
        out = await provider.call(entry.name, args, ctx)
        return CallOutcome(out, "error" if out.is_error else "ok", entry.exposed_name,
                           entry.upstream_id)

    def add_job(self, outcome: CallOutcome) -> str:
        jid = new_job_id()
        self.jobs[jid] = outcome
        return jid

    async def job_status(self, job_id: str, principal: Principal) -> CallOutcome:
        if job_id in self.jobs:
            return self.jobs[job_id]
        return CallOutcome(ToolResult.text("unknown job", is_error=True), "error", "status",
                           None, job_id=job_id)

    async def draft_status(self, draft_id: str, principal: Principal) -> CallOutcome:
        d = self.outbox.drafts.get(draft_id) if self.outbox else None
        if d is None:
            return CallOutcome(ToolResult.text("unknown draft", is_error=True), "error",
                               "status", None, draft_id=draft_id)
        status: CallStatus = "pending_confirmation" if d.status == "pending" else "ok"
        return CallOutcome(ToolResult.text(f"draft {d.status}",
                                           structured={"status": d.status}),
                           status, d.exposed_name, None, draft_id=draft_id)


class FakeUpstreamRegistry:
    def __init__(self, providers: list[ToolProvider] | None = None) -> None:
        self._providers = list(providers or [])
        self.remotes: dict[str, tuple[str, dict[str, str]]] = {}

    async def add_remote(self, namespace: str, url: str,
                         headers_secret_refs: dict[str, str]) -> str:
        uid = f"u_{namespace}"
        self.remotes[uid] = (url, dict(headers_secret_refs))
        self._providers.append(StaticToolProvider(namespace, [], kind="remote", provider_id=uid))
        return uid

    def providers(self) -> list[ToolProvider]:
        return list(self._providers)

    async def health(self) -> list[UpstreamHealth]:
        out = []
        for p in self._providers:
            out.append(UpstreamHealth(p.id, p.namespace, p.kind, "ok",
                                      tools=len(await p.list_tools())))
        return out


# ------------------------------------------------------------------ call log

class FakeCallLog:
    def __init__(self) -> None:
        self.records: list[CallRecord] = []

    async def record(self, rec: CallRecord) -> None:
        self.records.append(rec)

    async def usage(self, since: datetime) -> dict[str, list[datetime]]:
        out: dict[str, list[datetime]] = {}
        for r in self.records:
            if r.eval_run_id is None and r.ts >= since:
                out.setdefault(r.tool, []).append(r.ts)
        return out


# ------------------------------------------------------------------ events

InMemoryEventBus = LocalEventBus


# ------------------------------------------------------------------ secrets

class DictSecretResolver:
    """``SecretResolver`` over a dict (M1 stub: values from ``/data/secrets/dev.env``).

    ``bindings`` maps ref -> allowed upstream ids; a ref without a binding is allowed for
    any upstream. Resolved values are registered with ``scrubber`` so they never persist.
    """

    def __init__(self, values: dict[str, str] | None = None, *,
                 bindings: dict[str, set[str]] | None = None, locked: bool = False,
                 scrubber: Scrubber | None = None) -> None:
        self.values = dict(values or {})
        self.bindings = {k: set(v) for k, v in (bindings or {}).items()}
        self.locked = locked
        self.scrubber = scrubber
        if scrubber is not None:
            for v in self.values.values():
                scrubber.add_secret(v)

    @classmethod
    def from_env_file(cls, path: Path, **kw: Any) -> DictSecretResolver:
        values: dict[str, str] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
        return cls(values, **kw)

    async def resolve(self, ref: str, *, upstream_id: str, slot: str) -> str:
        if self.locked:
            raise VaultLocked("vault is locked")
        if ref not in self.values:
            raise SecretNotFound(ref)
        allowed = self.bindings.get(ref)
        if allowed is not None and upstream_id not in allowed:
            raise SecretNotAllowed(f"{ref} is not bound to {upstream_id}")
        return self.values[ref]


# ------------------------------------------------------------------ outbox

class AutoOutbox:
    """Outbox fake. ``auto_approve=True`` approves on creation (tests only, never prod)."""

    def __init__(self, *, auto_approve: bool = False,
                 executor: Callable[[Draft, dict[str, Any]], Awaitable[dict[str, Any]]]
                 | None = None, ttl: timedelta = timedelta(hours=24)) -> None:
        self.auto_approve = auto_approve
        self.executor = executor
        self.ttl = ttl
        self.drafts: dict[str, Draft] = {}
        self.args: dict[str, dict[str, Any]] = {}

    async def create_draft(self, entry: CatalogEntry, args: dict[str, Any],
                           ctx: CallContext) -> Draft:
        now = datetime.now(UTC)
        d = Draft(id=new_draft_id(), catalog_id=entry.id, exposed_name=entry.exposed_name,
                  status="pending", created_at=now, expires_at=now + self.ttl)
        self.drafts[d.id] = d
        self.args[d.id] = dict(args)
        if self.auto_approve:
            await self.approve(d.id, Approval("cli", "auto", now))
        return d

    async def approve(self, draft_id: str, approval: Approval) -> None:
        d = self.drafts[draft_id]
        if d.status != "pending":
            raise ValueError(f"draft {draft_id} is {d.status}")
        if not approval.approve:
            d.status = "rejected"
            return
        d.status = "approved"
        if self.executor is not None:
            d.result = await self.executor(d, self.args[draft_id])
            d.status = "sent"


# ------------------------------------------------------------------ profile

@dataclass
class StaticProfile:
    text: str = "Test owner. Prefers short answers."
    skill_list: list[tuple[str, str]] = field(default_factory=list)

    async def summary(self, max_chars: int) -> str:
        return self.text[:max_chars]

    async def skills(self) -> list[tuple[str, str]]:
        return list(self.skill_list)


# ------------------------------------------------------------------ bundle

@dataclass
class FakeServices:
    """Every contract wired together; ``FakeServices.build()`` for a ready set."""

    events: LocalEventBus
    catalog: FakeCatalogStore
    tiering: FakeTiering
    outbox: AutoOutbox
    dispatcher: FakeDispatcher
    upstreams: FakeUpstreamRegistry
    calllog: FakeCallLog
    secrets: DictSecretResolver
    profile: StaticProfile
    # M2a (WS-C0)
    devices: FakeDeviceRegistry = field(default_factory=FakeDeviceRegistry)
    applicability: FakeApplicability = field(default_factory=FakeApplicability)
    connectors: FakeConnectorRegistry = field(default_factory=FakeConnectorRegistry)
    connector_events: FakeConnectorEvents = field(default_factory=FakeConnectorEvents)
    secret_sink: DictSecretSink = field(default_factory=DictSecretSink)
    # M3 (ADR 0040): one owner passkey registered with both the approvals fake and the vault
    passkey: FakeAuthenticator = field(default_factory=FakeAuthenticator)
    approvals: FakeApprovals = field(default_factory=FakeApprovals)
    vault: FakeVault = field(default_factory=FakeVault.unlocked)
    inbox: FakeInbox = field(default_factory=FakeInbox)
    taint: FakeTaint = field(default_factory=FakeTaint)
    panel_sessions: FakePanelSessions = field(default_factory=FakePanelSessions)
    # M4 (ADR 0050). ``skills`` shares ``applicability``; ``profile_store`` is the M4 profile
    # (``profile`` stays the M1 ``StaticProfile`` for existing callers).
    curated: FakeCuratedCatalog = field(default_factory=FakeCuratedCatalog)
    registry_source: FakeRegistrySource = field(default_factory=FakeRegistrySource)
    registry_snapshots: FakeRegistrySnapshots = field(default_factory=FakeRegistrySnapshots)
    effects_review: FakeEffectsReview = field(default_factory=FakeEffectsReview)
    annotations: FakeAnnotations = field(default_factory=FakeAnnotations)
    embedder: FakeEmbedder = field(default_factory=FakeEmbedder)
    tagger: FakeTagger = field(default_factory=FakeTagger)
    skills: FakeSkillStore = field(init=False)
    profile_store: FakeProfileStore = field(default_factory=FakeProfileStore)
    files: FakeFileStore = field(default_factory=FakeFileStore)
    pre_receive: FakePreReceive = field(default_factory=FakePreReceive)
    scaffold: FakeScaffold = field(default_factory=FakeScaffold)
    image_builder: FakeImageBuilder = field(default_factory=FakeImageBuilder)

    def __post_init__(self) -> None:
        self.skills = FakeSkillStore(self.applicability)
        self.approvals.add_passkey(self.passkey)
        self.vault.state.passkeys.setdefault(
            self.passkey.credential_id, (self.passkey.public_key, self.passkey.label))

    @classmethod
    def build(cls) -> FakeServices:
        events = LocalEventBus()
        catalog = FakeCatalogStore(events)
        outbox = AutoOutbox()
        upstreams = FakeUpstreamRegistry()
        connectors = FakeConnectorRegistry()
        return cls(events=events, catalog=catalog, tiering=FakeTiering(catalog),
                   outbox=outbox, dispatcher=FakeDispatcher(catalog, outbox=outbox),
                   upstreams=upstreams, calllog=FakeCallLog(), secrets=DictSecretResolver(),
                   profile=StaticProfile(), connectors=connectors,
                   connector_events=FakeConnectorEvents(connectors),
                   secret_sink=DictSecretSink(connectors))


__all__ = [
    "SERVICE_TOOLS",
    "ApprovalRequired",
    "AutoOutbox",
    "DictSecretResolver",
    "DictSecretSink",
    "FakeAnnotations",
    "FakeApplicability",
    "FakeApprovals",
    "FakeAuthenticator",
    "FakeCallLog",
    "FakeCatalogStore",
    "FakeConnectorEvents",
    "FakeConnectorProvider",
    "FakeConnectorRegistry",
    "FakeCuratedCatalog",
    "FakeDeviceRegistry",
    "FakeDispatcher",
    "FakeEffectsReview",
    "FakeEmbedder",
    "FakeFileStore",
    "FakeImageBuilder",
    "FakeInbox",
    "FakeManifest",
    "FakePanelSessions",
    "FakePreReceive",
    "FakeProfileStore",
    "FakeRegistrySnapshots",
    "FakeRegistrySource",
    "FakeSandbox",
    "FakeScaffold",
    "FakeServices",
    "FakeSkillStore",
    "FakeTagger",
    "FakeTaint",
    "FakeTiering",
    "FakeUpstreamRegistry",
    "FakeVault",
    "InMemoryEventBus",
    "StaticProfile",
    "StaticToolProvider",
    "call_context",
    "clean_facts",
    "curated_entry",
    "def_hash",
    "device_view",
    "fake_manifest",
    "fake_totp",
    "fake_trust",
    "guest",
    "principal",
    "tool_def",
]
