"""``PgScaffoldStore`` over migration 0007: projects, the hourly test quota surviving a
restart (a new store and manager over the same DB), approved OCI registries (ADR 0057).
Needs ``SELFMCP_TEST_DATABASE_URL``."""

from __future__ import annotations

import shutil
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.contracts.scaffold import TEST_RUNS_PER_HOUR
from selfmcp_core.db.engine import session_factory
from selfmcp_core.testing.m4_fakes import FakeSandbox
from selfmcp_server.connectors.scaffold import (
    PgScaffoldStore,
    RegistryAllow,
    ScaffoldManager,
    ScaffoldSettings,
    default_templates,
)
from selfmcp_server.connectors.scaffold.store import ProjectRec

pytestmark = [pytest.mark.m4, pytest.mark.scaffold]


def _mgr(store: PgScaffoldStore, root: Path, clock: FrozenClock) -> ScaffoldManager:
    return ScaffoldManager(root=root / "user", sources_dir=root / "src",
                           reviews_dir=root / "rev",
                           templates=default_templates(ScaffoldSettings()), store=store,
                           sandbox=FakeSandbox(), clock=clock)


async def test_rows_round_trip(db_engine) -> None:
    store = PgScaffoldStore(session_factory(db_engine))
    clock = FrozenClock()
    conn = uuid.uuid4()
    rec = ProjectRec("pg-one", "python", "p", "owner", conn, "a" * 40, None, None,
                     clock.now())
    assert await store.add(rec) and not await store.add(rec)
    await store.set_head("pg-one", "b" * 40)
    await store.set_approved("pg-one", "b" * 40, "pg-one")
    got = await store.get("pg-one")
    assert got and got.head_sha == got.approved_sha == "b" * 40 and got.connection_id == conn
    assert [r.name for r in await store.all()] == ["pg-one"]
    rid = await store.start_run("pg-one", conn, clock.now())
    await store.finish_run(rid, "passed", 12)
    assert await store.runs_since(conn, clock.now() - timedelta(hours=1)) == 1
    assert await store.runs_since(None, clock.now() - timedelta(hours=1)) == 0
    await store.allow_registry("quay.example.net", None, clock.now())
    await store.allow_registry("quay.example.net", "ch_1", clock.now())  # upsert
    assert await store.registries() == ["quay.example.net"]
    assert await store.revoke_registry("quay.example.net")
    assert not await store.revoke_registry("quay.example.net")


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
async def test_quota_survives_a_restart(db_engine, tmp_path: Path) -> None:
    clock = FrozenClock()
    conn = str(uuid.uuid4())
    first = _mgr(PgScaffoldStore(session_factory(db_engine)), tmp_path, clock)
    await first.scaffold("pg-quota", "python", "q", principal_id="owner", connection_id=conn)
    for _ in range(TEST_RUNS_PER_HOUR - 1):
        assert (await first.test("pg-quota", connection_id=conn)).status == "passed"
    again = _mgr(PgScaffoldStore(session_factory(db_engine)), tmp_path, clock)
    last = await again.test("pg-quota", connection_id=conn)
    assert last.status == "passed" and last.runs_left_this_hour == 0
    assert (await again.test("pg-quota", connection_id=conn)).status == "quota"
    clock.advance(timedelta(hours=1, seconds=1))
    assert (await again.test("pg-quota", connection_id=conn)).status == "passed"


async def test_registry_allow_persists(db_engine) -> None:
    reg = RegistryAllow(PgScaffoldStore(session_factory(db_engine)), approvals=None,
                        allow_unverified=True)
    await reg.allow("Registry.Example.Org")
    fresh = RegistryAllow(PgScaffoldStore(session_factory(db_engine)), approvals=None)
    assert await fresh.allowed("registry.example.org/acme/tool:1")
    assert not await fresh.allowed("other.example.org/acme/tool:1")


async def test_quota_is_one_step_across_stores(db_engine) -> None:
    """Two processes (two stores, two pools) racing at 9/10 start exactly one run."""
    import asyncio

    from sqlalchemy.ext.asyncio import create_async_engine

    clock = FrozenClock()
    conn = uuid.uuid4()
    a = PgScaffoldStore(session_factory(db_engine))
    other = create_async_engine(db_engine.url.render_as_string(hide_password=False))
    try:
        b = PgScaffoldStore(session_factory(other))
        await a.add(ProjectRec("pg-race", "python", "p", "owner", conn, None, None, None,
                               clock.now()))
        since = clock.now() - timedelta(hours=1)
        for _ in range(TEST_RUNS_PER_HOUR - 1):
            await a.start_run("pg-race", conn, clock.now())
        got = await asyncio.gather(*[
            s.start_run_within("pg-race", conn, clock.now(), since, TEST_RUNS_PER_HOUR)
            for s in (a, b, a, b)])
        assert sum(1 for rid, _ in got if rid is not None) == 1
        assert await a.runs_since(conn, since) == TEST_RUNS_PER_HOUR
    finally:
        await other.dispose()
