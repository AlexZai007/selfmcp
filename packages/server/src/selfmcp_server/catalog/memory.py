"""In-memory ``CatalogStore`` with the real search/tags/names logic (tests, local dev).

Same behaviour as ``PgCatalogStore`` minus persistence; also used by the front's unit tests.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from selfmcp_core.contracts import CatalogDiff, CatalogEntry, ToolDef
from selfmcp_server.catalog.core import CatalogBase, Snapshot, apply_fields, plan_sync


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
                            tools: list[ToolDef], *, kind: str = "builtin") -> CatalogDiff:
        async with self._lock:
            existing = [e for e in self._rows.values() if e.upstream_id == upstream_id]
            taken = {e.exposed_name for e in self._rows.values()}
            plan = plan_sync(upstream_id, namespace, tools, existing, taken, self.thesaurus)
            for exp, f in plan.insert:
                e = CatalogEntry(id=self._next_id, upstream_id=upstream_id, namespace=namespace,
                                 name=f.name, exposed_name=exp, description="", purpose_line="",
                                 input_schema={}, effect="send", tags_en=[], tags_ru=[],
                                 status="active", def_hash="", pinned_manual=False,
                                 pinned_auto=False, long_running=False, secret_slots=[])
                self._rows[e.id] = apply_fields(e, f)
                self._next_id += 1
            for old, f in plan.update:
                self._rows[old.id] = apply_fields(old, f)
            for old in plan.gone:
                self._rows[old.id].status = "gone"
            diff = plan.diff
            assert diff is not None
            diff.version = await self._bump() if not diff.is_empty else self._version
            self._snap = None
            return diff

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
