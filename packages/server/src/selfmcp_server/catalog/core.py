"""Storage-independent catalog logic shared by the Postgres and in-memory stores.

A store only has to produce a ``Snapshot`` (all rows + version + pin scores) and persist a
``SyncPlan``; resolution, search, direct flags and the capability map live here.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts import (
    CatalogDiff,
    CatalogEntry,
    EventBus,
    Principal,
    Resolution,
    SearchHit,
    ToolDef,
)
from selfmcp_server.catalog.capability_map import build_capability_map
from selfmcp_server.catalog.defhash import def_hash
from selfmcp_server.catalog.purpose import purpose_line
from selfmcp_server.catalog.search import SearchIndex, Weights, schema_inline
from selfmcp_server.catalog.synonyms import Thesaurus, load_thesaurus
from selfmcp_server.catalog.tags import derive_tags, schema_texts
from selfmcp_server.tiering.names import exposed_name as make_exposed_name
from selfmcp_server.tiering.visibility import can_see

log = logging.getLogger(__name__)

INLINE_TOP = 3
_CLIENT_PREFIXES = ("mcp__self__", "self__", "self.", "self/", "self:")


class CatalogSettings(BaseSettings):
    """``SELFMCP_CATALOG_*``. Search weights are tuned by the eval harness, not by hand."""

    model_config = SettingsConfigDict(env_prefix="SELFMCP_CATALOG_", extra="ignore", frozen=True)

    synonyms_path: str | None = None
    refresh_interval_s: float = 1.0  # how stale another worker's catalog writes may look
    sync_builtins: bool = True
    w_name: float = 3.0
    w_namespace: float = 1.5
    w_tags: float = 2.5
    w_description: float = 1.0
    w_param: float = 0.8
    w_enum: float = 1.5
    w_fuzzy: float = 0.6
    w_coverage: float = 1.0
    w_usage: float = 0.10

    def weights(self) -> Weights:
        return Weights(name=self.w_name, namespace=self.w_namespace, tags=self.w_tags,
                       description=self.w_description, param=self.w_param, enum=self.w_enum,
                       fuzzy=self.w_fuzzy, coverage=self.w_coverage, usage=self.w_usage)


DirectNames = Callable[[Principal], Awaitable[set[str]]]
EventsGetter = Callable[[], EventBus | None]


@dataclass
class Snapshot:
    version: int
    entries: list[CatalogEntry]  # every row, any status
    scores: dict[str, float] = field(default_factory=dict)  # exposed -> pin score
    capability_map: str = ""
    pins_published_at: datetime | None = None
    stamp: Any = None  # store-specific change marker besides the version (pin scores)
    _index: SearchIndex | None = None
    _active: list[CatalogEntry] | None = None

    def active(self) -> list[CatalogEntry]:
        if self._active is None:
            self._active = sorted((e for e in self.entries if e.status == "active"),
                                  key=lambda e: e.exposed_name)
        return self._active


@dataclass
class EntryFields:
    """What a sync writes for one tool (no id / pins: those belong to the row)."""

    name: str
    description: str
    purpose_line: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any] | None
    effect: str
    effect_source: str
    tags_en: list[str]
    tags_ru: list[str]
    def_hash: str
    long_running: bool
    secret_slots: list[str]
    search_doc: str
    sensitive_output: bool = False  # manifest hint: needs ``msg:read``, taints the session
    # M4 (WS-Catalog): ``quarantined`` on a poisoning hit, ``changed`` when a pinned
    # definition changed; both hidden from search and calls until the owner releases them
    status: str = "active"
    hold_reason: str | None = None  # core-written (rule names), never upstream text
    # what the owner had accepted before a ``changed`` hold (description, def_hash), so the
    # release screen can show the difference; None for new tools
    held_previous: dict[str, Any] | None = None


def entry_fields(tool: ToolDef, namespace: str, thesaurus: Thesaurus) -> EntryFields:
    texts: list[tuple[float, str]] = [(3.0, tool.name), (1.0, tool.description)]
    params: list[str] = []
    for kind, text in schema_texts(tool.input_schema):
        texts.append((1.5 if kind == "enum" else 0.8, text))
        params.append(text)
    _, en, ru = derive_tags(thesaurus, texts)
    effect = tool.effect or "send"  # unclassified = send (ARCH §4.4)
    return EntryFields(
        name=tool.name, description=tool.description,
        purpose_line=purpose_line(tool.description, fallback=tool.name.replace("_", " ")),
        input_schema=dict(tool.input_schema or {"type": "object"}),
        annotations=tool.annotations, effect=effect,
        effect_source="declared" if tool.effect else "default",
        tags_en=en, tags_ru=ru, def_hash=def_hash(tool), long_running=tool.long_running,
        secret_slots=list(tool.secret_slots),
        search_doc=" ".join([namespace, tool.name, tool.description, *params, *en, *ru]),
        sensitive_output=bool(tool.sensitive_output),
    )


# (tool, names of other upstreams' tools) -> quarantine reason or None (catalog/poisoning.py)
Scanner = Callable[[ToolDef, Iterable[str]], "str | None"]
HELD_STATUSES = frozenset({"quarantined", "changed"})


@dataclass(frozen=True)
class HeldTool:
    """A tool the sync put on hold; the owner releases it (``release_tool``)."""

    upstream_id: str
    exposed_name: str
    status: str  # quarantined | changed
    reason: str
    def_hash: str = ""  # the held definition (the notice is per hold, not per tool)


HoldCallback = Callable[[list[HeldTool]], Awaitable[None]]
# called after a successful ``release_tool`` with the hold that ended (closes its notice)
ReleaseCallback = Callable[[HeldTool], Awaitable[None]]


def hold_notice_key(exposed_name: str, status: str, def_hash: str) -> str:
    """``dedupe_key`` of a ``catalog.hold`` notice: one per hold (tool, status, definition),
    so a later hold of the same tool never reuses an older notice with stale wording."""
    return f"catalog.hold:{exposed_name}:{status}:{def_hash[:16]}"


# Releasing a held tool always needs an approval for exactly this row and definition
# (``RELEASE_ACTION`` on ``release_target``), checked here at the store, not only by the
# panel confirm page. A ``quarantined`` tool raises trust over a scan hit, so only a
# passkey counts (ARCH §4.4 "until approved"); a ``changed`` one takes any owner factor.
RELEASE_ACTION = "connector.update"


def release_target(exposed_name: str, def_hash: str) -> str:
    return f"catalog:release:{exposed_name}:{def_hash[:16]}"


class ReleaseNeedsApproval(PermissionError):
    """A held tool was released without a fitting approval for it: nothing changed."""

    def __init__(self, target: str, *, passkey: bool = False) -> None:
        super().__init__("releasing a quarantined tool needs a passkey approval" if passkey
                         else "releasing a held tool needs an owner approval")
        self.target = target


def check_release(status: str, exposed_name: str, def_hash: str, approval: Any) -> None:
    from selfmcp_core.contracts.approvals import ApprovalToken

    target = release_target(exposed_name, def_hash)
    passkey = status == "quarantined"
    if not isinstance(approval, ApprovalToken) \
            or not approval.covers(RELEASE_ACTION, target) \
            or (passkey and approval.method != "passkey"):
        raise ReleaseNeedsApproval(target, passkey=passkey)


@dataclass(frozen=True)
class HoldDetail:
    """What the release screen shows: the core-written reason, and for a ``changed`` hold
    the description the owner had accepted before (upstream text, shown as data only)."""

    exposed_name: str
    status: str
    reason: str
    description: str
    def_hash: str
    previous_description: str | None = None
    previous_def_hash: str | None = None


@dataclass
class SyncPlan:
    insert: list[tuple[str, EntryFields]] = field(default_factory=list)  # (exposed, fields)
    update: list[tuple[CatalogEntry, EntryFields]] = field(default_factory=list)
    gone: list[CatalogEntry] = field(default_factory=list)
    held: list[HeldTool] = field(default_factory=list)
    diff: CatalogDiff | None = None


def plan_sync(upstream_id: str, namespace: str, tools: Iterable[ToolDef],
              existing: Iterable[CatalogEntry], taken: set[str],
              thesaurus: Thesaurus, *, scan: Scanner | None = None,
              other_tools: Iterable[str] = (), pin_changes: bool = False) -> SyncPlan:
    """Diff the upstream's reported tools against its rows. ``taken`` = all exposed names.

    ``scan`` (poisoning, ARCH §4.4) runs on every new or changed definition: a hit holds
    the tool as ``quarantined``. ``pin_changes`` (definition pinning, S5; every upstream
    that is not builtin): a changed ``def_hash`` holds the tool as ``changed``."""
    tools = list(tools)
    # a name this upstream reports itself is a sibling, not a cross-tool reference: a
    # second instance of the same connector ("use read_text_file instead") is not held
    own = {t.name for t in tools}
    others = [o for o in other_tools if o not in own]

    def hold(f: EntryFields, exposed: str, *, changed: bool) -> None:
        reason = scan(tool_by_name[f.name], others) if scan is not None else None
        if reason:
            f.status, f.hold_reason = "quarantined", reason
        elif changed and pin_changes:
            f.status, f.hold_reason = "changed", "definition changed"
        if f.status != "active" and changed and exposed in prev:
            f.held_previous = prev[exposed]
        if f.status != "active":
            plan.held.append(HeldTool(upstream_id, exposed, f.status, f.hold_reason or "",
                                       f.def_hash))

    tool_by_name: dict[str, ToolDef] = {}
    for t in tools:
        tool_by_name.setdefault(t.name, t)
    by_name = {e.name: e for e in existing}
    prev = {e.exposed_name: {"description": e.description, "def_hash": e.def_hash}
            for e in by_name.values() if e.def_hash}
    plan = SyncPlan(diff=CatalogDiff(upstream_id=upstream_id))
    assert plan.diff is not None
    seen: set[str] = set()
    for tool in tools:
        if tool.name in seen:
            continue
        seen.add(tool.name)
        f = entry_fields(tool, namespace, thesaurus)
        old = by_name.get(tool.name)
        if old is None:
            exp = make_exposed_name(namespace, tool.name, taken=taken)
            taken.add(exp)
            hold(f, exp, changed=False)
            plan.insert.append((exp, f))
            plan.diff.added.append(exp)
        elif old.status == "gone":  # came back: same row, same exposed name
            hold(f, old.exposed_name, changed=bool(old.def_hash) and old.def_hash != f.def_hash)
            plan.update.append((old, f))
            plan.diff.added.append(old.exposed_name)
        elif old.status != "active":
            # quarantined / changed rows wait for the owner: a re-list never releases them
            # and never rewrites what was reviewed (M3 definition pinning decides updates).
            plan.diff.unchanged += 1
        elif old.def_hash != f.def_hash:
            hold(f, old.exposed_name, changed=True)
            plan.update.append((old, f))
            plan.diff.changed.append(old.exposed_name)
        else:
            plan.diff.unchanged += 1
    for e in by_name.values():
        if e.name not in seen and e.status == "active":
            plan.gone.append(e)
            plan.diff.gone.append(e.exposed_name)
    return plan


def apply_fields(e: CatalogEntry, f: EntryFields) -> CatalogEntry:
    return replace(e, name=f.name, description=f.description, purpose_line=f.purpose_line,
                   input_schema=f.input_schema, effect=f.effect,  # type: ignore[arg-type]
                   tags_en=f.tags_en, tags_ru=f.tags_ru, status=f.status,  # type: ignore[arg-type]
                   def_hash=f.def_hash,
                   long_running=f.long_running, secret_slots=f.secret_slots,
                   # raise-only: a re-list or an update never lowers it (ARCH §4.10)
                   sensitive_output=e.sensitive_output or f.sensitive_output)


def normalize_raw_name(raw: str) -> str:
    s = raw.strip().strip("`'\"")
    for p in _CLIENT_PREFIXES:
        if s.lower().startswith(p):
            s = s[len(p):]
    return re.sub(r"[./:]+", "__", s)


class CatalogBase:
    """Read side of ``CatalogStore`` over a snapshot. Subclasses implement persistence."""

    # The store owns the ``catalog_changed`` event (ADR 0013 §11, ADR 0016): callers of
    # ``sync_upstream`` must not publish it again.
    publishes_catalog_changed = True

    def __init__(self, *, thesaurus: Thesaurus | None = None,
                 settings: CatalogSettings | None = None,
                 events: EventsGetter | None = None, require_thesaurus: bool = False) -> None:
        self.settings = settings or CatalogSettings()
        self.thesaurus = thesaurus or load_thesaurus(self.settings.synonyms_path,
                                                     required=require_thesaurus)
        self.weights = self.settings.weights()
        self._events = events or (lambda: None)
        self.direct_names: DirectNames | None = None  # installed by tiering
        self._lock = asyncio.Lock()
        # M4 (WS-Catalog): poisoning scan + definition pinning for non-builtin upstreams;
        # ``on_hold`` files an Inbox notice (set by the app; None in bare tests).
        from selfmcp_server.catalog.poisoning import PoisonScanner

        self.scanner: Scanner | None = PoisonScanner()
        self.on_hold: HoldCallback | None = None
        self.on_release: ReleaseCallback | None = None  # closes the hold's Inbox notice

    # ---- to implement
    async def snapshot(self) -> Snapshot:
        raise NotImplementedError

    async def sync_upstream(self, upstream_id: str, namespace: str, tools: list[ToolDef],
                            *, kind: str | None = None) -> CatalogDiff:
        """``kind``: the upstream's kind. The scan and definition pinning are off only for
        ``builtin``; ``None`` takes the kind already recorded for the upstream and, for an
        unknown upstream, a guarded one (fail closed: a caller that forgets the kind never
        turns guarding off)."""
        raise NotImplementedError

    async def apply_pins(self, auto: set[str] | None, scores: dict[str, float],
                         now: datetime) -> int:
        """Store pin scores; with ``auto``, replace the auto-pin set, bump and publish."""
        raise NotImplementedError

    async def set_manual_pin(self, exposed_name: str, pinned: bool) -> int:
        raise NotImplementedError

    async def ensure_upstream(self, upstream_id: str, namespace: str,
                              kind: str = "builtin") -> None:
        return None

    async def release_tool(self, exposed_name: str, *, actor: str,
                           approval: Any | None = None) -> bool:
        """Owner released a ``quarantined``/``changed`` tool: it becomes ``active`` with
        the definition it was held with. False when there is no such held tool. Every
        release needs an ``approval`` for ``release_target`` (a passkey one for
        ``quarantined``; else ``ReleaseNeedsApproval``); the caller (panel confirm)
        consumes it. On success ``on_release`` closes the hold's Inbox notice."""
        raise NotImplementedError

    async def hold_detail(self, exposed_name: str) -> HoldDetail | None:
        raise NotImplementedError

    async def rescan(self) -> list[HeldTool]:
        """One-off scan of every active tool of a non-builtin upstream (rows synced before
        the scan existed, or before a rule was added): hits become ``quarantined``. Run at
        startup / after an upgrade; idempotent."""
        raise NotImplementedError

    async def held(self) -> list[CatalogEntry]:
        """Tools waiting for the owner (``quarantined`` / ``changed``)."""
        return [e for e in (await self.snapshot()).entries if e.status in HELD_STATUSES]

    async def _report_held(self, held: list[HeldTool]) -> None:
        if held and self.on_hold is not None:
            try:
                await self.on_hold(held)
            except Exception:
                log.exception("catalog hold notice failed")

    async def _report_released(self, released: HeldTool) -> None:
        if self.on_release is not None:
            try:
                await self.on_release(released)
            except Exception:
                log.exception("catalog hold notice close failed")

    # ---- helpers
    def _index(self, snap: Snapshot) -> SearchIndex:
        if snap._index is None:
            snap._index = SearchIndex(snap.active(), self.thesaurus, self.weights)
        return snap._index

    def render_capability_map(self, entries: Iterable[CatalogEntry]) -> str:
        return build_capability_map(entries, self.thesaurus)

    async def _publish(self, version: int) -> None:
        """The store owns ``catalog_changed`` for every catalog write (ADR 0013).

        In a process whose ``PgEventBus`` was never started (CLI), open it just for the
        NOTIFY; a failed publish never undoes a committed write (clients refresh on TTL).
        """
        bus = self._events()
        if bus is None:
            return
        try:
            try:
                await bus.publish("catalog_changed", version)
            except RuntimeError:
                start, stop = getattr(bus, "start", None), getattr(bus, "stop", None)
                if start is None or stop is None:
                    raise
                await start()
                try:
                    await bus.publish("catalog_changed", version)
                finally:
                    await stop()
        except Exception:
            log.exception("catalog_changed publish failed",
                          extra={"fields": {"version": version}})

    # ---- CatalogStore protocol (read side)
    async def get(self, exposed_name: str) -> CatalogEntry | None:
        for e in (await self.snapshot()).active():
            if e.exposed_name == exposed_name:
                return e
        return None

    async def active(self) -> list[CatalogEntry]:
        return list((await self.snapshot()).active())

    async def capability_map(self) -> str:
        return (await self.snapshot()).capability_map

    async def version(self) -> int:
        return (await self.snapshot()).version

    async def scores(self) -> dict[str, float]:
        return dict((await self.snapshot()).scores)

    async def resolve(self, raw_name: str, *, principal: Principal | None = None
                      ) -> Resolution:
        """Exact name first (over every active tool, so the caller can answer
        ``insufficient_scope`` for a hidden exact name); with ``principal``, every repair
        step after that runs over the tools it may see only (F1), so a typo never lands on
        a hidden tool when a visible one matches."""
        active = (await self.snapshot()).active()
        by_exposed = {e.exposed_name: e for e in active}
        name = normalize_raw_name(raw_name)
        if raw_name in by_exposed:
            return Resolution(by_exposed[raw_name], "exact", [])
        if principal is not None:
            active = [e for e in active if can_see(principal, e)]
            by_exposed = {e.exposed_name: e for e in active}
        if name in by_exposed:
            return Resolution(by_exposed[name], "suffix", [])
        lower = {k.lower(): v for k, v in by_exposed.items()}
        if name.lower() in lower:
            return Resolution(lower[name.lower()], "fuzzy", [])
        native = [e for e in active if e.name == name or e.name.lower() == name.lower()]
        if len(native) == 1:
            return Resolution(native[0], "native", [])
        if len(name) >= 3:
            suffix = [e for e in active
                      if e.exposed_name.endswith(name) or name.endswith("__" + e.exposed_name)
                      or e.exposed_name.endswith("__" + name) or e.name.endswith(name)]
            if len(suffix) == 1:
                return Resolution(suffix[0], "suffix", [])
        else:
            suffix = []
        keys = {e.exposed_name.lower(): e for e in active}
        ranked = sorted(((difflib.SequenceMatcher(None, name.lower(), k).ratio(), k)
                         for k in keys), reverse=True)
        unique = len(ranked) == 1 or (ranked and ranked[1][0] < ranked[0][0] - 0.04)
        # a typo is repaired inside the namespace the caller named, never into another
        # one: "acct2__x" must not run "acct__x" of another copy (account) while the new
        # copy's tools are still being listed (ADR 0100)
        ns = name.split("__", 1)[0].lower() if "__" in name else None
        if ranked and ranked[0][0] >= 0.8 and unique and (
                ns is None or keys[ranked[0][1]].namespace.lower() == ns):
            return Resolution(keys[ranked[0][1]], "fuzzy", [])
        cands = [keys[k] for r, k in ranked[:3] if r >= 0.45]
        if not cands:
            cands = native[:3] or suffix[:3]
        if not cands:
            hits = await self.search(name.replace("__", " ").replace("_", " "), limit=3,
                                     principal=principal)
            cands = [h.entry for h in hits]
        return Resolution(None, "none", cands)

    async def search(self, query: str, *, upstream: str | None = None, limit: int = 8,
                     principal: Principal | None = None) -> list[SearchHit]:
        snap = await self.snapshot()
        limit = max(1, min(int(limit), 50))
        namespaces = None
        if upstream:
            u = upstream.strip().lower().replace("-", "_")
            namespaces = {e.namespace for e in snap.active()
                          if u in (e.namespace.lower().replace("-", "_"), e.upstream_id.lower())}
        # F1: hits are what this principal may call (scopes + upstream allow-list).
        allow = None if principal is None else (lambda e: can_see(principal, e))
        ranked = self._index(snap).search(query, namespaces=namespaces, limit=limit,
                                          usage=snap.scores, allow=allow)
        direct: set[str] = set()
        if principal is not None and self.direct_names is not None:
            direct = await self.direct_names(principal)
        hits = []
        for i, (e, score) in enumerate(ranked):
            is_direct = e.exposed_name in direct if self.direct_names is not None else (
                e.pinned_manual or e.pinned_auto)
            hits.append(SearchHit(entry=e, score=score,
                                  schema_inline=schema_inline(e.input_schema)
                                  if i < INLINE_TOP else None,
                                  direct=is_direct))
        return hits
