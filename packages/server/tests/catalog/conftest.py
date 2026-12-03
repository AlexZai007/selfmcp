"""Fixtures of the WS-Catalog (M4) tests: a migrated Postgres with clean catalog tables
(``m4_sessions``; ``m4_open`` for parametrised fixtures that pick the DB at run time) and
``add_upstream`` to create an upstream row of a given kind."""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import text

from selfmcp_core.db.engine import create_engine, session_factory

TABLES = ("tool_catalog", "upstream", "registry_entry", "registry_snapshot",
          "catalog_annotation", "inbox_item")


@asynccontextmanager
async def _open(db_settings: Any) -> AsyncIterator[Any]:
    engine = create_engine(db_settings)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {', '.join(TABLES)} CASCADE"))
        await conn.execute(text("UPDATE catalog_state SET version = 0, capability_map = '' "
                                "WHERE id = 1"))
    try:
        yield session_factory(engine)
    finally:
        await engine.dispose()


@pytest.fixture
def m4_open() -> Any:
    return _open


@pytest.fixture
async def m4_sessions(db_settings: Any) -> AsyncIterator[Any]:
    async with _open(db_settings) as sessions:
        yield sessions


async def _add_upstream(sessions: Any, uid: str, ns: str, kind: str = "remote",
                        title: str | None = None) -> None:
    async with sessions() as s, s.begin():
        await s.execute(text("INSERT INTO upstream (id, ns, kind, title) VALUES "
                             "(:id, :ns, :k, :t) ON CONFLICT (id) DO NOTHING"),
                        {"id": uid, "ns": ns, "k": kind, "t": title or ns})


@pytest.fixture
def add_upstream() -> Any:
    return _add_upstream


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record and refuse every outbound connection or DNS lookup (ADR 0020 #12)."""
    attempts: list[str] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        attempts.append(repr(args[1:] if args else kwargs)[:200])
        raise OSError("network disabled in this test")

    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, refuse)
    for name in ("getaddrinfo", "gethostbyname", "create_connection"):
        monkeypatch.setattr(socket, name, refuse)
    yield attempts
