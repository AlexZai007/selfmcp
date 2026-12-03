"""In-memory ``CatalogStore`` with the real search/tags/names logic (tests, local dev).

Same behaviour as ``PgCatalogStore`` minus persistence; also used by the front's unit tests.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from selfmcp_core.contracts import CatalogDiff, CatalogEntry, ToolDef
from selfmcp_server.catalog.core import (
    HELD_STATUSES,
    CatalogBase,
    HeldTool,
    HoldDetail,
    Snapshot,
    apply_fields,
    check_release,
    plan_sync,
)


class MemoryCatalogStore(CatalogBase):
    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self._rows: dict[int, CatalogEntry] = {}
        self._next_id = 1
        self._version = 0
        self._scores: dict[str, float] = {}
        self._map = ""
        self._pins_published_at: datetime | None = None
        self._snap: Snapshot | None = None
        self._kinds: dict[str, str] = {}  # upstream id -> kind (first one recorded wins)
        self._holds: dict[int, tuple[str, dict[str, Any] | None]] = {}  # reason, previous
        self._annotations: dict[int, dict[str, Any] | None] = {}

    async def ensure_upstream(self, upstream_id: str, namespace: str,
                              kind: str = "builtin") -> None:
        self._kinds.setdefault(upstream_id, kind)

    async def snapshot(self) -> Snapshot:
        if self._snap is None:
            self._snap = Snapshot(self._version, list(self._rows.values()), dict(self._scores),
                                  self._map, self._pins_published_at)
        return self._snap

    async def _bump(self) -> int:
        self._version += 1
        self._map = self.render_capability_map(self._rows.values())
        self._snap = None
        await self._publish(self._version)
        return self._version

    async def sync_upstream(self, upstream_id: str, namespace: str,
                            tools: list[ToolDef], *, kind: str | None = None) -> CatalogDiff:
        async with self._lock:
            existing = [e for e in self._rows.values() if e.upstream_id == upstream_id]
            taken = {e.exposed_name for e in self._rows.values()}
            # the recorded kind wins (like the Postgres upstream row); unknown = guarded
            ukind = self._kinds.setdefault(upstream_id, kind or "remote")
            guarded = ukind != "builtin"
            others = [e.name for e in self._rows.values()
                      if e.upstream_id != upstream_id and e.status == "active"]
            plan = plan_sync(upstream_id, namespace, tools, existing, taken, self.thesaurus,
                             scan=self.scanner if guarded else None,
                             other_tools=others if guarded else (), pin_changes=guarded)
            for exp, f in plan.insert:
                e = CatalogEntry(id=self._next_id, upstream_id=upstream_id, namespace=namespace,
                                 name=f.name, exposed_name=exp, description="", purpose_line="",
                                 input_schema={}, effect="send", tags_en=[], tags_ru=[],
                                 status="active", def_hash="", pinned_manual=False,
                                 pinned_auto=False, long_running=False, secret_slots=[])
                self._rows[e.id] = apply_fields(e, f)
                self._note(e.id, f)
                self._next_id += 1
            for old, f in plan.update:
                self._rows[old.id] = apply_fields(old, f)
                self._note(old.id, f)
            for old in plan.gone:
                self._rows[old.id].status = "gone"
            diff = plan.diff
            assert diff is not None
            diff.version = await self._bump() if not diff.is_empty else self._version
            self._snap = None
        await self._report_held(plan.held)
        return diff

    def _note(self, row_id: int, f: Any) -> None:
        self._annotations[row_id] = f.annotations
        if f.status in HELD_STATUSES:
            self._holds[row_id] = (f.hold_reason or "", f.held_previous)
        else:
            self._holds.pop(row_id, None)

    async def release_tool(self, exposed_name: str, *, actor: str,
                           approval: Any | None = None) -> bool:
        async with self._lock:
            hit = [e for e in self._rows.values() if e.exposed_name == exposed_name
                   and e.status in HELD_STATUSES]
            if not hit:
                return False
            e = hit[0]
            check_release(e.status, exposed_name, e.def_hash, approval)
            released = HeldTool(e.upstream_id, exposed_name, e.status,
                                self._holds.get(e.id, ("", None))[0], e.def_hash)
            e.status = "active"
            self._holds.pop(e.id, None)
            await self._bump()
        await self._report_released(released)
        return True

    async def hold_detail(self, exposed_name: str) -> HoldDetail | None:
        for e in self._rows.values():
            if e.exposed_name == exposed_name and e.status in HELD_STATUSES:
                reason, prev = self._holds.get(e.id, ("", None))
                return HoldDetail(e.exposed_name, e.status, reason, e.description, e.def_hash,
                                  (prev or {}).get("description"), (prev or {}).get("def_hash"))
        return None

    async def rescan(self) -> list[HeldTool]:
        held: list[HeldTool] = []
        async with self._lock:
            if self.scanner is None:
                return held
            names = {u: [e.name for e in self._rows.values()
                         if e.upstream_id == u and e.status == "active"]
                     for u in {e.upstream_id for e in self._rows.values()}}
            for e in list(self._rows.values()):
                if e.status != "active" or self._kinds.get(e.upstream_id) == "builtin":
                    continue
                others = [n for u, ns in names.items() if u != e.upstream_id for n in ns
                          if n not in names[e.upstream_id]]
                tool = ToolDef(e.name, e.description, e.input_schema,
                               annotations=self._annotations.get(e.id))
                reason = self.scanner(tool, others)
                if reason:
                    e.status = "quarantined"  # type: ignore[assignment]
                    self._holds[e.id] = (reason, None)
                    held.append(HeldTool(e.upstream_id, e.exposed_name, "quarantined", reason,
                                        e.def_hash))
            if held:
                await self._bump()
        await self._report_held(held)
        return held

    # ---- pins (used by tiering)
    async def apply_pins(self, auto: set[str] | None, scores: dict[str, float],
                         now: datetime) -> int:
        """Store scores; when ``auto`` is given, replace the auto-pin set and publish."""
        async with self._lock:
            self._scores = dict(scores)
            self._snap = None
            if auto is None:
                return self._version
            for e in self._rows.values():
                e.pinned_auto = e.exposed_name in auto and e.status == "active"
            self._pins_published_at = now
            return await self._bump()

    async def set_manual_pin(self, exposed_name: str, pinned: bool) -> int:
        async with self._lock:
            hit = [e for e in self._rows.values() if e.exposed_name == exposed_name]
            if not hit:
                raise KeyError(exposed_name)
            hit[0].pinned_manual = pinned
            return await self._bump()
