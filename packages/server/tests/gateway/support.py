"""Shared test helpers for gateway/calllog tests (loaded by path from conftests)."""

from __future__ import annotations

import difflib
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from selfmcp_core.contracts import CatalogDiff, CatalogEntry, Resolution, SearchHit, ToolDef
from selfmcp_core.db.models import ToolCatalog

REPO = Path(__file__).resolve().parents[4]
FIXTURE = REPO / "tests" / "fixtures" / "upstreams" / "remote_fixture" / "server.py"
READ_TOOLS = ["echo", "add", "slow", "fail", "big_result", "whoami", "toggle_extra", "extra"]


def load_by_path(name: str, path: Path) -> ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def remote_fixture() -> ModuleType:
    return load_by_path("selfmcp_remote_fixture", FIXTURE)


def _hash(t: ToolDef) -> str:
    doc = {"n": t.name, "d": t.description, "s": t.input_schema, "a": t.annotations}
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


class PgTestCatalog:
    """Minimal DB-backed CatalogStore for integration tests until WS3 lands.

    Writes real ``tool_catalog`` rows (the outbox FK needs them) and reads them back,
    so a second process (the CLI) sees the same catalog.
    """

    def __init__(self, engine: Any, events: Any = None) -> None:
        self._engine = engine
        self.events = events

    def _row(self, r: Any) -> CatalogEntry:
        return CatalogEntry(
            id=r.id, upstream_id=r.upstream_id, namespace=r.exposed_name.split("__")[0],
            name=r.name, exposed_name=r.exposed_name, description=r.description,
            purpose_line=r.purpose_line, input_schema=r.schema_json, effect=r.effect,
            tags_en=list(r.tags_en), tags_ru=list(r.tags_ru), status=r.status,
            def_hash=r.def_hash, pinned_manual=r.pinned_manual, pinned_auto=r.pinned_auto,
            long_running=r.long_running, secret_slots=list(r.secret_slots),
            sensitive_output=bool(r.sensitive_output))

    async def sync_upstream(self, upstream_id: str, namespace: str,
                            tools: list[ToolDef], *, kind: str | None = None
                            ) -> CatalogDiff:
        diff = CatalogDiff(upstream_id=upstream_id)
        async with self._engine().begin() as conn:
            old = {r.name: r for r in (await conn.execute(
                select(ToolCatalog).where(ToolCatalog.upstream_id == upstream_id))).all()}
            for t in tools:
                h = _hash(t)
                vals = dict(upstream_id=upstream_id, name=t.name,
                            exposed_name=f"{namespace}__{t.name}", description=t.description,
                            schema_json=t.input_schema, annotations=t.annotations,
                            effect=t.effect or "send", def_hash=h, status="active",
                            long_running=t.long_running, secret_slots=list(t.secret_slots),
                            sensitive_output=t.sensitive_output)
                stmt = pg_insert(ToolCatalog).values(**vals)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["upstream_id", "name"],
                    set_={k: stmt.excluded[k] for k in vals if k not in ("upstream_id", "name")})
                await conn.execute(stmt)
                o = old.get(t.name)
                if o is None or o.status == "gone":
                    diff.added.append(vals["exposed_name"])
                elif o.def_hash != h or o.effect != vals["effect"]:
                    diff.changed.append(vals["exposed_name"])
                else:
                    diff.unchanged += 1
            names = {t.name for t in tools}
            for n, o in old.items():
                if n not in names and o.status != "gone":
                    await conn.execute(update(ToolCatalog).where(ToolCatalog.id == o.id)
                                       .values(status="gone"))
                    diff.gone.append(o.exposed_name)
            if not diff.is_empty:
                diff.version = (await conn.execute(text(
                    "UPDATE catalog_state SET version = version + 1 WHERE id = 1 "
                    "RETURNING version"))).scalar_one()
            else:
                diff.version = await self._version(conn)
        return diff

    async def _version(self, conn: Any) -> int:
        return int((await conn.execute(text(
            "SELECT version FROM catalog_state WHERE id = 1"))).scalar_one())

    async def get(self, exposed_name: str) -> CatalogEntry | None:
        async with self._engine().connect() as conn:
            r = (await conn.execute(select(ToolCatalog).where(
                ToolCatalog.exposed_name == exposed_name,
                ToolCatalog.status == "active"))).first()
        return self._row(r) if r else None

    async def active(self) -> list[CatalogEntry]:
        async with self._engine().connect() as conn:
            rows = (await conn.execute(select(ToolCatalog).where(
                ToolCatalog.status == "active").order_by(ToolCatalog.exposed_name))).all()
        return [self._row(r) for r in rows]

    async def resolve(self, raw_name: str) -> Resolution:
        active = await self.active()
        native = [e for e in active if e.name == raw_name]
        if len(native) == 1:
            return Resolution(native[0], "native", [])
        by = {e.exposed_name: e for e in active}
        close = difflib.get_close_matches(raw_name, list(by), n=3, cutoff=0.6)
        return Resolution(None, "none", [by[c] for c in close])

    async def search(self, query: str, *, upstream: str | None = None, limit: int = 8,
                     principal: Any = None) -> list[SearchHit]:
        return [SearchHit(e, 1.0, None, False) for e in await self.active()
                if query in e.exposed_name][:limit]

    async def capability_map(self) -> str:
        return ""

    async def version(self) -> int:
        async with self._engine().connect() as conn:
            return await self._version(conn)


# ---------------------------------------------------------------- app wiring for tests

MY_MODULES = ("selfmcp_server.calllog", "selfmcp_server.modules.outbox", "selfmcp_server.gateway")


def write_dev_env(data_dir: Path, values: dict[str, str]) -> None:
    d = data_dir / "secrets"
    d.mkdir(parents=True, exist_ok=True)
    (d / "dev.env").write_text("".join(f"{k}={v}\n" for k, v in values.items()),
                               encoding="utf-8")


class Harness:
    """A started AppContext with the WS4/WS6 modules and the given extra modules."""

    def __init__(self, settings: Any, *, extra: list[Any] | None = None,
                 services: dict[str, Any] | None = None) -> None:
        from selfmcp_server.app import build_context

        self.ctx = build_context(settings, modules=[*(extra or []), *MY_MODULES],
                                 services=services or {})

    @property
    def services(self) -> Any:
        return self.ctx.services

    @property
    def dispatcher(self) -> Any:
        return self.ctx.services.dispatcher

    @property
    def registry(self) -> Any:
        return self.ctx.services.upstreams

    async def __aenter__(self) -> Harness:
        for hook in self.ctx.startup:
            await hook()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        for hook in reversed(self.ctx.shutdown):
            await hook()
        if self.ctx._engine is not None:
            await self.ctx._engine.dispose()
