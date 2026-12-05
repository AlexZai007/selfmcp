"""Regression (installer e2e): the worker runs as uid 10002 and cannot read the app's
``server.key`` (0600, uid 10001; ADR 0051 #5). Registering the owner bot must not read the
key, and a process that cannot read it gets a clear error, not a crash at start."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from selfmcp_core.settings import Settings
from selfmcp_server.app import AppContext
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.modules import owner_bot
from selfmcp_server.modules.owner_bot import BotState, OwnerBotError

URL = "https://hub.example.test"


@pytest.fixture
def unreadable_key(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    reads: list[Path] = []

    def denied(self: ServerKey) -> bytes:
        reads.append(self.path)
        raise PermissionError(13, "Permission denied", str(self.path))

    monkeypatch.setattr(ServerKey, "_load", denied)
    return reads


async def test_worker_starts_without_reading_the_server_key(
        tmp_path: Path, unreadable_key: list[Path], caplog: pytest.LogCaptureFixture) -> None:
    ctx = AppContext(Settings(env="test", data_dir=tmp_path, public_url=URL))
    owner_bot.register(ctx)
    ctx.process = "worker"
    for hook in ctx.startup:
        await hook()
    bot = owner_bot.get(ctx)
    assert bot is not None and unreadable_key == []
    # first real use in a process without the key: a clear error, logged once per try
    st = BotState(bot_id=1, chat_id=2)
    with caplog.at_level(logging.ERROR), pytest.raises(OwnerBotError, match="server key"):
        bot._button("a", "ref", 0, st)
    assert unreadable_key and any(
        "server key cannot be read" in r.getMessage() for r in caplog.records)
    for hook in reversed(ctx.shutdown):
        await hook()


async def test_key_is_derived_once_on_first_use(tmp_path: Path) -> None:
    ctx = AppContext(Settings(env="test", data_dir=tmp_path, public_url=URL))
    owner_bot.register(ctx)
    bot = owner_bot.get(ctx)
    assert bot is not None
    key_file = ctx.settings.secrets_dir / "server.key"
    assert not key_file.exists()  # nothing read or created at setup
    st = BotState(bot_id=1, chat_id=2)
    first = bot._button("a", "ref", 0, st)
    assert key_file.exists() and bot._button("a", "ref", 0, st) == first
