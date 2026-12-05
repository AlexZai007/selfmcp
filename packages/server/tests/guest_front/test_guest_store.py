"""``GuestStore`` contract on memory and Postgres (``SELFMCP_TEST_DATABASE_URL``)."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from selfmcp_core.contracts.spaces import LinkPerms, ShareLink, Space
from selfmcp_core.settings import Settings
from selfmcp_server.auth.guest import (
    GuestTokenRecord,
    LoginRecord,
    MemoryGuestStore,
    SqlGuestStore,
)

pytestmark = pytest.mark.m7
NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)


@pytest.fixture(scope="module")
def guest_db_url() -> Iterator[str]:
    import psycopg

    from selfmcp_core.db import migrate

    admin = os.environ.get("SELFMCP_TEST_DATABASE_URL")
    if not admin:
        if os.environ.get("SELFMCP_REQUIRE_DB") == "1":
            pytest.fail("SELFMCP_TEST_DATABASE_URL is required (SELFMCP_REQUIRE_DB=1)")
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    base = Settings(database_url=admin).libpq_conninfo()  # type: ignore[arg-type]
    name = f"selfmcp_guest_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = base.rsplit("/", 1)[0] + "/" + name
    try:
        migrate.upgrade(Settings(database_url=url))  # type: ignore[arg-type]
        yield url
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(params=["memory", pytest.param("sql", marks=pytest.mark.integration)])
async def store_and_link(request: pytest.FixtureRequest) -> AsyncIterator[tuple[Any, uuid.UUID]]:
    if request.param == "memory":
        yield MemoryGuestStore(), uuid.uuid4()
        return
    from selfmcp_core.db.engine import create_engine, session_factory
    from selfmcp_server.modules.spaces.sql import SqlSpaceRepo

    url = request.getfixturevalue("guest_db_url")
    engine = create_engine(Settings(database_url=url))  # type: ignore[arg-type]
    maker = session_factory(engine)
    repo = SqlSpaceRepo(lambda: maker)
    space = Space(uuid.uuid4(), "Project X")
    await repo.insert_space(space)
    link = ShareLink(uuid.uuid4(), space.id, "Partner", LinkPerms(notes="read"), True,
                     NOW, NOW + timedelta(days=7))
    await repo.insert_link(link, uuid.uuid4().bytes + uuid.uuid4().bytes)
    try:
        yield SqlGuestStore(lambda: maker), link.id
    finally:
        await engine.dispose()


async def test_guests_logins_and_tokens(store_and_link: tuple[Any, uuid.UUID]) -> None:
    store, link_id = store_and_link
    a1 = await store.anonymous_guest(link_id)
    assert a1 == await store.anonymous_guest(link_id) and a1.email_hash is None
    g1 = await store.verified_guest(link_id, "h1", "a@example.org", "Dana")
    g2 = await store.verified_guest(link_id, "h1", "a@example.org", "Dana B")
    assert g1.id == g2.id and g2.verified and g2.display_name == "Dana B"
    assert (await store.get_guest(g1.id)).link_id == link_id
    rec = LoginRecord(uuid.uuid4(), link_id, "h1", b"c" * 32, b"b" * 32, b"s" * 32, "ipd",
                      NOW, NOW + timedelta(minutes=10))
    await store.add_login(rec)
    assert await store.bump_attempts(rec.id) == 1
    assert await store.count_logins(since=NOW - timedelta(hours=1), email_hash="h1") == 1
    assert await store.count_logins(since=NOW - timedelta(hours=1), ip="other") == 0
    assert await store.use_login(rec.id, NOW) is True
    assert await store.use_login(rec.id, NOW) is False
    fam = uuid.uuid4()
    for kind, h in (("access", b"a" * 32), ("refresh", b"r" * 32)):
        await store.add_token(GuestTokenRecord(h, kind, link_id, g1.id, fam,
                                               NOW + timedelta(hours=1)))
    assert (await store.get_token(b"r" * 32)).kind == "refresh"
    assert await store.use_token(b"r" * 32, NOW) is True
    assert await store.use_token(b"r" * 32, NOW) is False
    assert await store.revoke_family(fam, NOW) >= 1
    assert (await store.get_token(b"a" * 32)).revoked_at is not None
    await store.add_token(GuestTokenRecord(b"x" * 32, "access", link_id, g1.id, uuid.uuid4(),
                                           NOW + timedelta(hours=1)))
    assert await store.revoke_link(link_id, NOW) >= 1
    await store.event("guest_login", True, ip="ipd", detail="digest")
