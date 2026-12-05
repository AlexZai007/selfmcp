"""ADR 0102: Settings -> Notifications & Telegram. The three steps are on the page;
connecting a bot, a new binding code and "Telegram is enough" ask for a passkey or a code;
asking for more and disconnecting do not."""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from selfmcp_server.modules.owner_bot import OwnerBot, Sources, StateStore
from selfmcp_server.modules.owner_bot.tokens import VaultTokenStore

from .conftest import Env

PAGE = "/panel/telegram"


def _fake() -> Any:
    name = "selfmcp_owner_bot_fake_botapi"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).parents[1] / "owner_bot" / "fake_botapi.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


F = _fake()


@pytest.fixture
async def tg(owner: Env) -> AsyncIterator[tuple[Env, Any]]:
    api = F.FakeBotApi()
    base = api.start()
    owner.deps.owner_bot = OwnerBot(
        state=StateStore(None), tokens=VaultTokenStore(owner.vault), sources=Sources(),
        approvals=lambda: owner.approvals, key=os.urandom(32),
        public_url=owner.deps.public_url, clock=owner.clock, api_base=base)
    try:
        yield owner, api
    finally:
        api.stop()


async def test_page_steps_connect_bind_classes(tg: tuple[Env, Any]) -> None:
    env, api = tg
    page = (await env.get(PAGE)).text
    assert "@BotFather" in page and "/newbot" in page and 'name="token"' in page
    assert 'href="/panel/telegram"' in page  # a Settings tab
    r = await env.post(PAGE + "/connect", {"token": F.TOKEN})
    assert r.headers["location"].startswith("/panel/confirm/")  # asks for the factor
    assert not env.deps.owner_bot.state.connected
    done = await env.approve(r)
    assert done.headers["location"] == PAGE + "?tg=connected"
    page = (await env.get(PAGE)).text
    code = env.deps.owner_bot.shown_code()
    assert code and f"/start {code}" in page and f"t.me/{F.USERNAME}?start={code}" in page
    assert F.TOKEN not in page
    api.user_says(4242, f"/start {code}")
    await env.deps.owner_bot.poll_once()
    page = (await env.get(PAGE)).text
    assert "your chat is connected" in page
    # asking for more saves at once; Telegram becoming enough asks for the factor
    r = await env.post(PAGE + "/classes", {"cls.send": "factor"})
    assert r.headers["location"] == PAGE + "?tg=saved"
    assert env.deps.owner_bot.state.choice("send") == "factor"
    r = await env.post(PAGE + "/classes", {"cls.send": "telegram"})
    assert r.headers["location"].startswith("/panel/confirm/")
    await env.approve(r)
    assert env.deps.owner_bot.state.choice("send") == "telegram"
    assert (await env.post(PAGE + "/test")).headers["location"] == PAGE + "?tg=tested"
    assert "test message" in api.sent[-1]["text"]
    r = await env.post(PAGE + "/disconnect")
    assert r.headers["location"] == PAGE + "?tg=disconnected"
    assert not env.deps.owner_bot.state.connected


async def test_bad_token_says_what_to_do(tg: tuple[Env, Any]) -> None:
    env, _api = tg
    r = await env.approve(await env.post(PAGE + "/connect", {"token": "nope"}))
    assert r.headers["location"] == PAGE + "?tg=failed"
    page = (await env.get(r.headers["location"])).text
    assert "@BotFather" in page and "does not look like a bot token" in page
