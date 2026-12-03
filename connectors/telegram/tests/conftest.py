"""Shared fixtures: a scripted fake Telegram world and a fake Bot API on loopback."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer
from selfmcp_tg import fake, fake_botapi, watcher
from selfmcp_tg.server import build_server
from selfmcp_tg.settings import Settings

SESSION = "fxtg_test-session-0123456789"
API_HASH = "0123456789abcdef" * 2  # fixture value, not a real hash
ALICE, BOB, TEAM, NEWS = 2001, 2002, -3001, -1004001


@pytest.fixture
def world() -> fake.FakeWorld:
    w = fake.FakeWorld(now=1_800_000_000)
    w.sessions.add(SESSION)
    w.add_chat(ALICE, "Alice Example", username="alice_example")
    w.add_chat(BOB, "Bob Example")
    w.add_chat(TEAM, "Team chat", kind="group")
    w.add_chat(NEWS, "News channel", kind="channel", username="news_example")
    w.add_message(ALICE, "Lunch at noon tomorrow?", date=1_800_000_010)
    w.add_message(ALICE, "Sure, see you there", outgoing=True, date=1_800_000_020)
    w.add_message(BOB, "The invoice is attached", date=1_800_000_030,
                  media=fake.A.Media(kind="document", name="invoice.pdf",
                                     mime="application/pdf", size=11), blob=b"%PDF-fixture")
    w.add_message(TEAM, "Release notes are ready", sender_id=ALICE,
                  sender_name="Alice Example", date=1_800_000_040)
    w.add_message(NEWS, "Lunch menus of the week", date=1_800_000_050)
    return w


@pytest.fixture
def botapi() -> Iterator[fake_botapi.FakeBotApi]:
    api = fake_botapi.FakeBotApi()
    api.base = api.start()  # type: ignore[attr-defined]
    try:
        yield api
    finally:
        api.stop()


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watcher, "EMIT_RATE", 1000.0)
    monkeypatch.setattr(watcher, "EMIT_BACKOFF_S", 0.01)
    monkeypatch.setattr(watcher, "EMIT_STUCK_S", 0.02)


async def until(cond: Callable[[], bool], *, within_s: float = 3.0) -> None:
    async with asyncio.timeout(within_s):
        while not cond():  # noqa: ASYNC110 - polling test doubles
            await asyncio.sleep(0.01)


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict[str, Any]]] = []
        self.fail: Exception | None = None

    async def emit(self, type: str, data: Any) -> None:
        if self.fail is not None:
            raise self.fail
        self.items.append((type, dict(data)))

    async def wait(self, n: int) -> list[dict[str, Any]]:
        await until(lambda: len(self.items) >= n)
        return [d for _, d in self.items]


@pytest.fixture
def events() -> Events:
    return Events()


Make = Callable[..., MCPServer]


@pytest.fixture
def make(world: fake.FakeWorld, tmp_path: Path, events: Events) -> Make:
    def _make(*, session: str = SESSION, bot: fake_botapi.FakeBotApi | None = None,
              bot_owner: int | None = None, watch: bool = False, state_dir: Path | None = None,
              **kw: Any) -> MCPServer:
        s = Settings(api_id=12345, api_hash=API_HASH, session=session,
                     bot_token=bot.token if bot else "", bot_owner_id=bot_owner,
                     bot_api_base=bot.base if bot else "",  # type: ignore[attr-defined]
                     state_dir=state_dir or tmp_path / "state", adapter="fake", **kw)
        return build_server(s, fake.factory(world), watch=watch, emit=events.emit)
    return _make


class H:
    """Helpers and ids for the tests (test modules cannot import each other here)."""

    SESSION, ALICE, BOB, TEAM, NEWS = SESSION, ALICE, BOB, TEAM, NEWS
    until = staticmethod(until)

    @staticmethod
    async def call(client: Any, name: str, args: dict[str, Any] | None = None) -> Any:
        r = await client.call_tool(name, args or {})
        assert not r.is_error, r.content
        return r.structured_content

    @staticmethod
    async def err(client: Any, name: str, args: dict[str, Any] | None = None) -> str:
        r = await client.call_tool(name, args or {})
        assert r.is_error, r.structured_content
        return str(r.content[0].text)


@pytest.fixture
def h() -> type[H]:
    return H
