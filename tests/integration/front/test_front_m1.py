"""M1 front integration: the real MCP front over real WS3 (Postgres catalog + tiering), the
real WS4 gateway (registry + dispatcher + outbox) and the real WS6 call log.

Run: docker compose -f deploy/compose.test.yaml up -d db
     SELFMCP_TEST_DATABASE_URL=... uv run pytest tests/integration -m "m1 and front" -q
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import anyio
import pytest
from sqlalchemy import text

from selfmcp_core.db.engine import create_engine
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import StaticProfile, StaticToolProvider, principal, tool_def
from selfmcp_server.app import create_app
from selfmcp_server.catalog.fixtures import catalog300
from selfmcp_server.catalog.store import PgCatalogStore
from selfmcp_server.gateway import GatewayDispatcher, GatewayRegistry
from selfmcp_server.mcp_front.service_tools import SERVICE_TOOL_NAMES
from selfmcp_server.mcp_front.testing import TokenMapVerifier, client, serve
from selfmcp_server.tiering.view import Tiering

pytestmark = [pytest.mark.m1, pytest.mark.front, pytest.mark.integration,
              pytest.mark.timeout(120)]

_ROOT = Path(__file__).resolve().parents[3]
FIXTURE = _ROOT / "tests" / "fixtures" / "upstreams" / "remote_fixture" / "server.py"
READ_TOOLS = ["echo", "add", "slow", "fail", "big_result", "whoami"]
MODULES = ["selfmcp_server.calllog", "selfmcp_server.catalog", "selfmcp_server.tiering",
           "selfmcp_server.modules.outbox", "selfmcp_server.gateway",
           "selfmcp_server.mcp_front"]


def _remote_fixture() -> ModuleType:
    name = "selfmcp_remote_fixture"  # same module name as the gateway tests: one SENT list
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURE)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


@pytest.fixture(scope="module")
def fixture_url() -> Iterator[str]:
    url, stop, _srv = _remote_fixture().serve_in_thread()
    try:
        yield url
    finally:
        stop()


@pytest.fixture
async def clean_db(db_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    engine = create_engine(db_settings)
    async with engine.begin() as conn:
        # pins are scored from call history: other suites leave tool_call rows behind
        await conn.execute(text("TRUNCATE tool_catalog, upstream, tool_call CASCADE"))
        await conn.execute(text("UPDATE catalog_state SET version = 0, capability_map = '', "
                                "pins_published_at = NULL WHERE id = 1"))
    await engine.dispose()
    return db_settings


async def _rows(engine: object, ns: str) -> list[tuple[str, str, str, str]]:
    async with engine.connect() as conn:  # type: ignore[attr-defined]
        res = await conn.execute(text(
            "SELECT call_id, tool, via, status FROM tool_call WHERE tool LIKE :p "
            "ORDER BY ts"), {"p": f"{ns}\\_\\_%"})
        return [tuple(r) for r in res.all()]


async def test_front_on_real_catalog_tiering_and_gateway(clean_db: Settings,
                                                         fixture_url: str) -> None:
    fx = _remote_fixture()
    ns, marker = "f" + uuid.uuid4().hex[:7], uuid.uuid4().hex
    notes = StaticToolProvider("notes", [
        tool_def(name, f"{name.split('_')[1].capitalize()} the owner's notes.")
        for name in ("notes_search", "notes_read", "notes_write")])
    compact = principal(family="codex", mode="compact")
    full = principal(family="claude-code", mode="full")
    app = create_app(
        clean_db, modules=[*MODULES[:5], lambda ctx: ctx.add_builtin_provider(notes),
                           MODULES[5]],
        services={"profile": StaticProfile("Fixture owner."),
                  "token_verifier": TokenMapVerifier({"c": compact, "f": full})})
    svc = app.state.ctx.services
    store, engine = svc.catalog, svc.tiering
    assert isinstance(store, PgCatalogStore) and isinstance(engine, Tiering)
    assert isinstance(svc.dispatcher, GatewayDispatcher)
    registry = svc.upstreams
    assert isinstance(registry, GatewayRegistry)

    async with serve(app) as url:  # startup: the registry syncs the builtin provider
        for cat_ns, tools in catalog300().items():  # search corpus (not called here)
            await store.sync_upstream(f"u_{cat_ns}", cat_ns, tools, kind="remote")
        assert await store.get("notes_search") is not None

        async with client(url, "c") as modern, client(url, "f", mode="legacy") as legacy:
            assert [t.name for t in (await modern.list_tools()).tools] == list(
                SERVICE_TOOL_NAMES)
            assert len((await legacy.list_tools()).tools) == 7 + 80

            # The gateway's own catalog_changed (add_remote -> sync) reaches the client.
            async with modern.listen(tools_list_changed=True) as sub:
                await registry.add_remote(ns, fixture_url, {},
                                          effects={"read": READ_TOOLS})
                with anyio.fail_after(2):
                    async for _ in sub:
                        break
            assert await store.get(f"{ns}__echo") is not None

            async with modern.listen(tools_list_changed=True) as sub:
                change = await engine.recompute_now()  # cold start pins
                assert change.published and "notes_search" in change.pinned
                with anyio.fail_after(2):
                    async for _ in sub:
                        break
            listed = [t.name for t in (await modern.list_tools()).tools]
            assert {"notes_search", "notes_read", "notes_write"} <= set(listed[7:]), listed

            r = await modern.call_tool("search_tools", {"query": "видео"})
            assert "media__veo_create" in [t["name"] for t in r.structured_content["tools"]]

            # call_tool (native name, string arguments) and a direct call reach the upstream.
            r = await modern.call_tool("call_tool", {"name": f"{ns}.echo",
                                                     "arguments": '{"text": "via-call"}'})
            assert not r.is_error and r.content[0].text == "via-call"
            r = await legacy.call_tool(f"{ns}__echo", {"text": "via-direct"})
            assert not r.is_error and r.content[0].text == "via-direct"

            # A send tool is drafted, never executed.
            r = await modern.call_tool("call_tool", {"name": f"{ns}__send_message",
                                                     "arguments": {"to": "someone",
                                                                   "text": marker}})
            assert not r.is_error
            assert r.structured_content["status"] == "pending_confirmation"
            await asyncio.sleep(0.5)
            assert not any(m["text"] == marker for m in fx.SENT)

    await svc.calllog.flush()
    db = create_engine(clean_db)
    try:
        rows = await _rows(db, ns)
    finally:
        await db.dispose()
    direct = "direct" if f"{ns}__echo" in await engine.direct_names(full) else "direct_unlisted"
    assert [(tool, via, status) for _, tool, via, status in rows] == [
        (f"{ns}__echo", "call_tool", "ok"), (f"{ns}__echo", direct, "ok"),
        (f"{ns}__send_message", "call_tool", "pending_confirmation")]
    assert len({cid for cid, *_ in rows}) == 3  # exactly one row per call
