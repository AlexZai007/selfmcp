"""Migrations against a real Postgres (needs SELFMCP_TEST_DATABASE_URL)."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from selfmcp_core.db import migrate
from selfmcp_core.events import PgEventBus
from selfmcp_core.settings import Settings

pytestmark = pytest.mark.integration


def test_db_check_clean(migrated_db_url):
    migrate.check(Settings(database_url=migrated_db_url))  # raises on drift


async def test_tool_call_lands_in_month_partition(db_session):
    now = datetime.now(UTC)
    await db_session.execute(text(
        "INSERT INTO tool_call (ts, call_id, client_family, client_mode, protocol_version, tool,"
        " tier, via, args_hash, args_size, duration_ms, status)"
        " VALUES (:ts, 'c_1', 'codex', 'compact', '2026-07-28', 'rf__echo', 'catalog',"
        " 'call_tool', '\\x00', 0, 1, 'ok')"), {"ts": now})
    part = (await db_session.execute(text(
        "SELECT tableoid::regclass::text FROM tool_call WHERE call_id = 'c_1'"))).scalar_one()
    assert part == f"tool_call_y{now:%Y}m{now:%m}"


async def test_catalog_state_seeded_and_procrastinate_present(db_session):
    v = (await db_session.execute(text("SELECT version FROM catalog_state WHERE id = 1"))
         ).scalar_one()
    assert v == 0
    n = (await db_session.execute(text(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'procrastinate_jobs'"
    ))).scalar_one()
    assert n == 1


async def test_pg_event_bus_roundtrip(db_settings):
    a = PgEventBus(db_settings.libpq_conninfo())
    b = PgEventBus(db_settings.libpq_conninfo())
    await a.start()
    await b.start()
    try:
        sub = b.subscribe("catalog_changed")
        await a.publish("catalog_changed", 42)
        assert await asyncio.wait_for(anext(sub), 5) == 42
    finally:
        await a.stop()
        await b.stop()
