"""Shared pytest fixtures (loaded from the repo-root ``conftest.py``).

DB fixtures need ``SELFMCP_TEST_DATABASE_URL`` (admin URL of a throwaway server, e.g.
``deploy/compose.test.yaml``). Without it, tests using them are skipped, unless
``SELFMCP_REQUIRE_DB=1`` (CI integration job), which turns the skip into a failure.
Each test session gets a fresh database with all migrations applied.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from selfmcp_core.db.engine import create_engine, session_factory
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import FakeServices

TEST_DB_ENV = "SELFMCP_TEST_DATABASE_URL"


def _admin_url() -> str | None:
    url = os.environ.get(TEST_DB_ENV)
    if not url:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail(f"{TEST_DB_ENV} is required (SELFMCP_REQUIRE_DB=1)")
        pytest.skip(f"{TEST_DB_ENV} not set (docker compose -f deploy/compose.test.yaml up -d db)")
    return url


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Test settings: fakes on, data dir in tmp, in-process events."""
    return Settings(env="test", use_fakes=True, data_dir=tmp_path / "data", log_json=False)


@pytest.fixture
def fakes() -> FakeServices:
    return FakeServices.build()


@pytest.fixture(scope="session")
def migrated_db_url() -> Iterator[str]:
    """A fresh database at Alembic head for this session; dropped afterwards."""
    import psycopg

    from selfmcp_core.db import migrate

    admin = Settings(database_url=_admin_url())  # type: ignore[arg-type]
    name = f"selfmcp_test_{uuid.uuid4().hex[:10]}"
    base = admin.libpq_conninfo()
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = base.rsplit("/", 1)[0] + "/" + name
    try:
        migrate.upgrade(Settings(database_url=url))  # type: ignore[arg-type]
        yield url
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def db_settings(migrated_db_url: str, tmp_path: Path) -> Settings:
    return Settings(env="test", database_url=migrated_db_url,  # type: ignore[arg-type]
                    data_dir=tmp_path / "data", log_json=False)


@pytest.fixture
async def db_engine(db_settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(db_settings)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with session_factory(db_engine)() as session:
        yield session
        await session.rollback()


LIVE_ENV = "SELFMCP_LIVE"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """M4 (ADR 0050): ``live`` tests talk to real third-party accounts (Telegram, mail; B5).
    They never run by default, in CI or in ``make ci-local``; ``SELFMCP_LIVE=1`` opts in."""
    if os.environ.get(LIVE_ENV) == "1":
        return
    skip = pytest.mark.skip(reason=f"live account test (B5); set {LIVE_ENV}=1 to run")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)
