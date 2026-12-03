"""Postgres ``CatalogStore`` (tables ``upstream``, ``tool_catalog``, ``catalog_state``).

Rows keep a stable id per ``(upstream_id, name)``; a tool that disappears becomes ``gone``
and comes back on the same row (same exposed name, pins kept). Every effective change bumps
``catalog_state.version``, regenerates the capability map in the same transaction and,
after commit, publishes ``catalog_changed``. Reads come from a snapshot cached per version
(re-checked at most every ``refresh_interval_s``), so search never waits on SQL.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core.contracts import CatalogDiff, CatalogEntry, ToolDef
from selfmcp_server.catalog.core import (
    CatalogBase,
    EntryFields,
    HeldTool,
    HoldDetail,
    Snapshot,
    check_release,
    plan_sync,
)

_COLS = """t.id, t.upstream_id, u.ns, t.name, t.exposed_name, t.description, t.purpose_line,
t.schema_json, t.effect, t.tags_en, t.tags_ru, t.status, t.def_hash, t.pinned_manual,
t.pinned_auto, t.long_running, t.secret_slots, t.score, t.sensitive_output"""

_TSV = ("to_tsvector('simple', :doc) || to_tsvector('english', :doc) "
        "|| to_tsvector('russian', :doc)")

_INSERT = (
    "INSERT INTO tool_catalog (upstream_id, name, exposed_name, description, purpose_line, "
    "schema_json, annotations, effect, effect_source, tags_en, tags_ru, tsv, def_hash, status, "
    "long_running, secret_slots, sensitive_output, hold_reason, held_previous) "
    "VALUES (:u, :name, :exp, :description, :purpose_line, "
    "CAST(:schema AS jsonb), CAST(:annotations AS jsonb), :effect, :effect_source, :tags_en, "
    ":tags_ru, " + _TSV + ", :def_hash, :status, :long_running, :secret_slots, "
    ":sensitive_output, :hold_reason, CAST(:held_previous AS jsonb))")
_UPDATE = (
    "UPDATE tool_catalog SET name = :name, description = :description, "  # noqa: S608
    "purpose_line = :purpose_line, schema_json = CAST(:schema AS jsonb), "
    "annotations = CAST(:annotations AS jsonb), effect = :effect, "
    "effect_source = :effect_source, tags_en = :tags_en, tags_ru = :tags_ru, "
    "tsv = " + _TSV + ", def_hash = :def_hash, status = :status, "
    "long_running = :long_running, secret_slots = :secret_slots, "
    "hold_reason = :hold_reason, held_previous = CAST(:held_previous AS jsonb), "
    # raise-only: once a tool is known to return sensitive content it stays marked
    "sensitive_output = (sensitive_output OR :sensitive_output), updated_at = now() "
    "WHERE id = :id")


def _row_entry(r: Any) -> CatalogEntry:
    schema = r.schema_json if isinstance(r.schema_json, dict) else json.loads(r.schema_json or "{}")
    return CatalogEntry(
        id=r.id, upstream_id=r.upstream_id, namespace=r.ns, name=r.name,
        exposed_name=r.exposed_name, description=r.description, purpose_line=r.purpose_line,
        input_schema=schema, effect=r.effect, tags_en=list(r.tags_en or []),
        tags_ru=list(r.tags_ru or []), status=r.status, def_hash=r.def_hash,
        pinned_manual=r.pinned_manual, pinned_auto=r.pinned_auto, long_running=r.long_running,
        secret_slots=list(r.secret_slots or []),
        sensitive_output=bool(r.sensitive_output))


def _params(f: EntryFields) -> dict[str, Any]:
    return {"name": f.name, "description": f.description, "purpose_line": f.purpose_line,
            "schema": json.dumps(f.input_schema, ensure_ascii=False),
            "annotations": json.dumps(f.annotations) if f.annotations is not None else None,
            "effect": f.effect, "effect_source": f.effect_source, "tags_en": f.tags_en,
            "tags_ru": f.tags_ru, "def_hash": f.def_hash, "long_running": f.long_running,
            "secret_slots": f.secret_slots, "sensitive_output": f.sensitive_output,
            "status": f.status, "doc": f.search_doc[:20000],
            "hold_reason": f.hold_reason if f.status != "active" else None,
            "held_previous": json.dumps(f.held_previous, ensure_ascii=False)
            if f.held_previous is not None and f.status != "active" else None}


class PgCatalogStore(CatalogBase):
    def __init__(self, sessions: async_sessionmaker[AsyncSession] | Any, **kw: Any) -> None:
        """``sessions``: a session factory, or a zero-arg callable returning one (lazy)."""
        super().__init__(**kw)
        self._sessions_src = sessions
        self._snap: Snapshot | None = None
        self._checked = 0.0

    @property
    def sessions(self) -> async_sessionmaker[AsyncSession]:
        src = self._sessions_src
        return src if isinstance(src, async_sessionmaker) else src()  # type: ignore[no-any-return]

    def invalidate(self) -> None:
        self._checked = 0.0

    # ---- read side
    async def snapshot(self) -> Snapshot:
        now = time.monotonic()
        if self._snap is not None and now - self._checked < self.settings.refresh_interval_s:
            return self._snap
        async with self.sessions() as s:
            st = (await s.execute(text(
                "SELECT version, changed_at, capability_map, pins_published_at "
                "FROM catalog_state WHERE id = 1"))).one()
            # changed_at also moves when only pin scores change (no version bump, no event),
            # so another process's nightly scores reach search and full-mode ordering.
            if (self._snap is None or self._snap.version != st.version
                    or self._snap.stamp != st.changed_at):
                rows = (await s.execute(text(
                    f"SELECT {_COLS} FROM tool_catalog t JOIN upstream u ON u.id = t.upstream_id "  # noqa: S608
                    "ORDER BY t.exposed_name"))).all()
                self._snap = Snapshot(
                    version=st.version, entries=[_row_entry(r) for r in rows],
                    scores={r.exposed_name: float(r.score) for r in rows if r.score},
                    capability_map=st.capability_map, pins_published_at=st.pins_published_at,
                    stamp=st.changed_at)
        self._checked = time.monotonic()
        return self._snap

    # ---- write side
    async def ensure_upstream(self, upstream_id: str, namespace: str,
                              kind: str = "builtin") -> None:
        async with self.sessions() as s, s.begin():
            await self._ensure_upstream(s, upstream_id, namespace, kind)

    @staticmethod
    async def _ensure_upstream(s: AsyncSession, upstream_id: str, namespace: str,
                               kind: str) -> None:
        await s.execute(text(
            "INSERT INTO upstream (id, ns, kind) VALUES (:id, :ns, :kind) "
            "ON CONFLICT (id) DO NOTHING"), {"id": upstream_id, "ns": namespace, "kind": kind})

    async def _bump(self, s: AsyncSession, *, remap: bool, pins_at: datetime | None = None
                    ) -> int:
        cap = None
        if remap:
            rows = (await s.execute(text(
                f"SELECT {_COLS} FROM tool_catalog t JOIN upstream u ON u.id = t.upstream_id "  # noqa: S608
                "WHERE t.status = 'active'"))).all()
            cap = self.render_capability_map(_row_entry(r) for r in rows)
        v = (await s.execute(text(
            "UPDATE catalog_state SET version = version + 1, changed_at = clock_timestamp(), "
            "capability_map = COALESCE(:cap, capability_map), "
            "pins_published_at = COALESCE(:pins_at, pins_published_at) "
            "WHERE id = 1 RETURNING version"), {"cap": cap, "pins_at": pins_at})).scalar_one()
        return int(v)

    async def sync_upstream(self, upstream_id: str, namespace: str,
                            tools: list[ToolDef], *, kind: str | None = None) -> CatalogDiff:
        async with self._lock, self.sessions() as s:
            async with s.begin():
                # an unknown upstream is recorded guarded unless the caller says builtin
                await self._ensure_upstream(s, upstream_id, namespace, kind or "remote")
                version = (await s.execute(text(
                    "SELECT version FROM catalog_state WHERE id = 1 FOR UPDATE"))).scalar_one()
                rows = (await s.execute(text(
                    f"SELECT {_COLS} FROM tool_catalog t JOIN upstream u ON u.id = t.upstream_id "  # noqa: S608
                    "WHERE t.upstream_id = :u"), {"u": upstream_id})).all()
                taken = set((await s.execute(text(
                    "SELECT exposed_name FROM tool_catalog"))).scalars())
                # the upstream row's kind, not the caller's default: builtins are ours
                ukind = (await s.execute(text("SELECT kind FROM upstream WHERE id = :u"),
                                         {"u": upstream_id})).scalar_one_or_none()
                guarded = ukind != "builtin"
                others = list((await s.execute(text(
                    "SELECT name FROM tool_catalog WHERE upstream_id <> :u "
                    "AND status = 'active'"), {"u": upstream_id})).scalars()) if guarded else []
                plan = plan_sync(upstream_id, namespace, tools, [_row_entry(r) for r in rows],
                                 taken, self.thesaurus,
                                 scan=self.scanner if guarded else None, other_tools=others,
                                 pin_changes=guarded)
                for exp, f in plan.insert:
                    await s.execute(text(_INSERT), {"u": upstream_id, "exp": exp, **_params(f)})
                for old, f in plan.update:
                    await s.execute(text(_UPDATE), {"id": old.id, **_params(f)})
                if plan.gone:
                    await s.execute(text(
                        "UPDATE tool_catalog SET status = 'gone', pinned_auto = false, "
                        "updated_at = now() WHERE id = ANY(:ids)"),
                        {"ids": [e.id for e in plan.gone]})
                diff = plan.diff
                assert diff is not None
                diff.version = (await self._bump(s, remap=True) if not diff.is_empty
                                else int(version))
            if not diff.is_empty:
                self.invalidate()
                await self._publish(diff.version)
        # outside the catalog lock: a slow or re-entrant Inbox callback blocks no sync
        await self._report_held(plan.held)
        return diff

    async def release_tool(self, exposed_name: str, *, actor: str,
                           approval: Any | None = None) -> bool:
        async with self._lock, self.sessions() as s:
            async with s.begin():
                row = (await s.execute(text(
                    "SELECT id, upstream_id, status, def_hash, hold_reason FROM tool_catalog "
                    "WHERE exposed_name = :n "
                    "AND status IN ('quarantined', 'changed') FOR UPDATE"),
                    {"n": exposed_name})).one_or_none()
                if row is None:
                    return False
                check_release(row.status, exposed_name, row.def_hash, approval)
                released = HeldTool(row.upstream_id, exposed_name, row.status,
                                    row.hold_reason or "", row.def_hash or "")
                await s.execute(text(
                    "UPDATE tool_catalog SET status = 'active', hold_reason = NULL, "
                    "held_previous = NULL, updated_at = now() WHERE id = :id"), {"id": row.id})
                version = await self._bump(s, remap=True)
            self.invalidate()
            await self._publish(version)
        await self._report_released(released)
        return True

    async def hold_detail(self, exposed_name: str) -> HoldDetail | None:
        async with self.sessions() as s:
            r = (await s.execute(text(
                "SELECT exposed_name, status, hold_reason, description, def_hash, "
                "held_previous FROM tool_catalog WHERE exposed_name = :n "
                "AND status IN ('quarantined', 'changed')"), {"n": exposed_name})).one_or_none()
        if r is None:
            return None
        prev = r.held_previous if isinstance(r.held_previous, dict) else (
            json.loads(r.held_previous) if r.held_previous else {})
        return HoldDetail(r.exposed_name, r.status, r.hold_reason or "", r.description,
                          r.def_hash, prev.get("description"), prev.get("def_hash"))

    async def rescan(self) -> list[HeldTool]:
        held: list[HeldTool] = []
        if self.scanner is None:
            return held
        async with self._lock, self.sessions() as s:
            async with s.begin():
                rows = (await s.execute(text(
                    "SELECT t.id, t.upstream_id, t.name, t.exposed_name, t.description, "
                    "t.schema_json, t.annotations, t.status, t.def_hash, u.kind "
                    "FROM tool_catalog t JOIN upstream u ON u.id = t.upstream_id "
                    "WHERE t.status = 'active' ORDER BY t.id FOR UPDATE OF t"))).all()
                names: dict[str, set[str]] = {}
                for r in rows:
                    names.setdefault(r.upstream_id, set()).add(r.name)
                for r in rows:
                    if r.kind == "builtin":
                        continue
                    own = names[r.upstream_id]
                    others = [n for u, ns in names.items() if u != r.upstream_id
                              for n in ns if n not in own]
                    schema = r.schema_json if isinstance(r.schema_json, dict) else json.loads(
                        r.schema_json or "{}")
                    ann = r.annotations if isinstance(r.annotations, dict) or \
                        r.annotations is None else json.loads(r.annotations)
                    reason = self.scanner(ToolDef(r.name, r.description, schema,
                                                  annotations=ann), others)
                    if not reason:
                        continue
                    await s.execute(text(
                        "UPDATE tool_catalog SET status = 'quarantined', hold_reason = :r, "
                        "pinned_auto = false, updated_at = now() WHERE id = :id"),
                        {"r": reason, "id": r.id})
                    held.append(HeldTool(r.upstream_id, r.exposed_name, "quarantined", reason,
                                            r.def_hash or ""))
                version = await self._bump(s, remap=True) if held else None
            if version is not None:
                self.invalidate()
                await self._publish(version)
        await self._report_held(held)
        return held

    async def apply_pins(self, auto: set[str] | None, scores: dict[str, float],
                         now: datetime) -> int:
        async with self._lock, self.sessions() as s:
            async with s.begin():
                await s.execute(text("UPDATE tool_catalog SET score = 0 WHERE score <> 0"))
                if scores:
                    await s.execute(text(
                        "UPDATE tool_catalog SET score = :score WHERE exposed_name = :n"),
                        [{"n": n, "score": float(v)} for n, v in scores.items()])
                if auto is None:
                    version = (await s.execute(text(
                        "UPDATE catalog_state SET changed_at = clock_timestamp() WHERE id = 1 "
                        "RETURNING version"))).scalar_one()
                else:
                    await s.execute(text(
                        "UPDATE tool_catalog SET pinned_auto = "
                        "(exposed_name = ANY(:auto) AND status = 'active')"),
                        {"auto": sorted(auto)})
                    version = await self._bump(s, remap=False, pins_at=now)
            self.invalidate()
            if auto is not None:
                await self._publish(int(version))
            return int(version)

    async def set_manual_pin(self, exposed_name: str, pinned: bool) -> int:
        async with self._lock, self.sessions() as s:
            async with s.begin():
                n = (await s.execute(text(
                    "UPDATE tool_catalog SET pinned_manual = :p WHERE exposed_name = :n"),
                    {"p": pinned, "n": exposed_name})).rowcount  # type: ignore[attr-defined]
                if not n:
                    raise KeyError(exposed_name)
                version = await self._bump(s, remap=False)
            self.invalidate()
            await self._publish(version)
            return version
