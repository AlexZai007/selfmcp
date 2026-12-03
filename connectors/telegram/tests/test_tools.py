"""User-account tools on the fake adapter: read, search, send, media, limits, denials."""

from __future__ import annotations

import base64
from typing import Any

import pytest
from mcp import Client
from selfmcp_tg import fake, server

pytestmark = [pytest.mark.m2b, pytest.mark.connectors]


async def started(srv: Any) -> Any:
    assert await srv.tg.start() is True
    return srv


async def test_tool_list_and_reserved_names(make: Any) -> None:
    async with Client(make()) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert set(tools) == {"chats", "history", "search", "get_media", "send", "reply",
                              "forward", "__setup", "__health", "__notify"}
        for name in ("chats", "history", "search", "get_media"):
            assert tools[name].annotations.read_only_hint is True
        for name in ("send", "reply", "forward"):
            assert tools[name].annotations.read_only_hint is False


async def test_not_logged_in_tools_point_to_setup(make: Any, h: Any) -> None:
    srv = make(session="")
    assert await srv.tg.start() is False
    async with Client(srv) as c:
        assert (await h.call(c, "__health"))["status"] == "auth_required"
        for name, args in (("chats", {}), ("search", {"query": "x"}),
                           ("send", {"chat": "2001", "text": "hi"})):
            assert "setup" in await h.err(c, name, args)
    srv = make(session="fxtg_revoked-by-telegram")
    assert await srv.tg.start() is False
    assert srv.tg.health()["status"] == "auth_required"
    assert "log in again" in srv.tg.health()["reason"]


async def test_chats_history_search(make: Any, h: Any) -> None:
    async with Client(await started(make())) as c:
        r = await h.call(c, "chats")
        assert [x["id"] for x in r["chats"]] == [h.NEWS, h.TEAM, h.BOB, h.ALICE]
        assert r["chats"][0]["kind"] == "channel"
        r = await h.call(c, "chats", {"query": "ALICE"})
        assert [x["id"] for x in r["chats"]] == [h.ALICE]

        r = await h.call(c, "history", {"chat": "@alice_example"})
        assert r["chat_id"] == h.ALICE
        assert [m["text"] for m in r["messages"]] == ["Sure, see you there",
                                                      "Lunch at noon tomorrow?"]
        assert r["messages"][0]["outgoing"] is True and r["messages"][1]["from"] == "Alice Example"
        r = await h.call(c, "history", {"chat": str(h.ALICE), "limit": 5, "before_id": 2})
        assert [m["id"] for m in r["messages"]] == [1]

        r = await h.call(c, "search", {"query": "lunch"})  # every chat, newest first
        assert [(m["chat_id"], m["id"]) for m in r["messages"]] == [(h.NEWS, 1), (h.ALICE, 1)]
        r = await h.call(c, "search", {"query": "LUNCH", "chat": str(h.ALICE)})
        assert [m["chat"] for m in r["messages"]] == ["Alice Example"]
        assert "empty" in await h.err(c, "search", {"query": "  "})
        assert "does not" in (await h.err(c, "history", {"chat": "@nobody_here"})).lower() \
            or "no chat" in await h.err(c, "history", {"chat": "@nobody_here"})
        assert "no chat" in await h.err(c, "history", {"chat": "999"})
        for bad in ("--5", "\u00b2", "-", "1" * 30, "\u0663"):  # not ids: looked up, not int()
            await h.err(c, "history", {"chat": bad})


async def test_send_reply_forward(make: Any, world: fake.FakeWorld, h: Any) -> None:
    async with Client(await started(make())) as c:
        r = await h.call(c, "send", {"chat": str(h.ALICE), "text": "On my way"})
        assert r == {"status": "sent", "chat_id": h.ALICE, "message_id": 3}
        assert world.messages[h.ALICE][-1].text == "On my way"
        r = await h.call(c, "reply", {"chat": "@alice_example", "message_id": 1,
                                      "text": "Yes"})
        assert r["reply_to"] == 1 and world.messages[h.ALICE][-1].reply_to == 1
        r = await h.call(c, "forward", {"from_chat": str(h.BOB), "message_ids": [1, 1],
                                        "to_chat": str(h.TEAM)})
        assert r["chat_id"] == h.TEAM and len(r["message_ids"]) == 1
        assert world.messages[h.TEAM][-1].text == "The invoice is attached"
        assert "1 to 4096" in await h.err(c, "send", {"chat": str(h.ALICE), "text": " "})
        assert "1 to 4096" in await h.err(c, "send", {"chat": str(h.ALICE), "text": "x" * 4097})
        assert "1 to 20" in await h.err(c, "forward", {
            "from_chat": str(h.BOB), "message_ids": list(range(1, 30)), "to_chat": str(h.TEAM)})
        assert "no message" in await h.err(c, "reply", {"chat": str(h.ALICE),
                                                        "message_id": 99, "text": "x"})


async def test_get_media(make: Any, world: fake.FakeWorld, h: Any, monkeypatch: Any) -> None:
    async with Client(await started(make())) as c:
        r = await c.call_tool("get_media", {"chat": str(h.BOB), "message_id": 1})
        assert not r.is_error
        assert r.structured_content == {"kind": "document", "filename": "invoice.pdf",
                                        "mime": "application/pdf", "size": 12}
        blob = r.content[1].resource
        assert base64.b64decode(blob.blob) == b"%PDF-fixture"
        assert blob.mime_type == "application/pdf"
        assert "no file" in await h.err(c, "get_media", {"chat": str(h.ALICE),
                                                         "message_id": 1})
        monkeypatch.setattr(server, "MEDIA_MAX_BYTES", 4)
        assert "larger" in await h.err(c, "get_media", {"chat": str(h.BOB), "message_id": 1})


async def test_flood_wait_and_send_rate_limit(make: Any, world: fake.FakeWorld, h: Any,
                                              monkeypatch: Any) -> None:
    async with Client(await started(make())) as c:
        world.flood_next = 37
        text = await h.err(c, "search", {"query": "lunch"})
        assert "wait 37 s" in text
        assert (await h.call(c, "search", {"query": "lunch"}))["returned"] == 2
        monkeypatch.setattr(server, "SENDS_PER_MIN", 2)
        for _ in range(2):
            await h.call(c, "send", {"chat": str(h.ALICE), "text": "hi"})
        before = len(world.messages[h.ALICE])
        assert "Too many messages" in await h.err(c, "send", {"chat": str(h.ALICE),
                                                              "text": "hi"})
        assert len(world.messages[h.ALICE]) == before


async def test_session_revoked_while_running(make: Any, world: fake.FakeWorld, h: Any) -> None:
    async with Client(await started(make())) as c:
        world.sessions.clear()
        assert "log in again" in await h.err(c, "chats")
        assert (await h.call(c, "__health"))["status"] == "auth_required"


# ---------------------------------------------------------------- deny_values: the bot chat

async def test_bot_chat_denied_in_arguments_and_results(make: Any, world: fake.FakeWorld,
                                                        botapi: Any, h: Any) -> None:
    bot = botapi.bot_id
    world.add_chat(bot, "Notify bot", kind="bot", username=botapi.username)
    world.add_message(bot, "New draft to approve https://hub.example.test/i/abc lunch",
                      date=1_800_000_900)
    world.add_message(bot, "/start lunch", outgoing=True, date=1_800_000_901)
    world.add_message(h.TEAM, "bot says lunch in the group", sender_id=bot,
                      sender_name="Notify bot", date=1_800_000_902)
    async with Client(await started(make(bot=botapi, bot_owner=4242))) as c:
        r = await h.call(c, "chats", {"limit": 4})
        assert bot not in [x["id"] for x in r["chats"]] and r["returned"] == 4
        assert (await h.call(c, "chats", {"query": "notify"}))["chats"] == []
        r = await h.call(c, "search", {"query": "lunch", "limit": 2})
        assert [(m["chat_id"], m["id"]) for m in r["messages"]] == [(h.NEWS, 1), (h.ALICE, 1)]
        r = await h.call(c, "history", {"chat": str(h.TEAM)})
        assert all(m["from_id"] != bot for m in r["messages"]) and r["returned"] == 1

        denied = "not available"
        for ref in (str(bot), "@" + botapi.username, f"https://t.me/{botapi.username}"):
            assert denied in await h.err(c, "history", {"chat": ref})
            assert denied in await h.err(c, "search", {"query": "draft", "chat": ref})
            assert denied in await h.err(c, "send", {"chat": ref, "text": "/start x"})
            assert denied in await h.err(c, "reply", {"chat": ref, "message_id": 1,
                                                      "text": "x"})
            assert denied in await h.err(c, "get_media", {"chat": ref, "message_id": 1})
            assert denied in await h.err(c, "forward", {"from_chat": ref, "message_ids": [1],
                                                        "to_chat": str(h.ALICE)})
            assert denied in await h.err(c, "forward", {"from_chat": str(h.ALICE),
                                                        "message_ids": [1], "to_chat": ref})
        # the bot's message inside another chat cannot be forwarded or replied to either
        assert denied in await h.err(c, "forward", {"from_chat": str(h.TEAM),
                                                    "message_ids": [2], "to_chat": str(h.ALICE)})
        assert denied in await h.err(c, "reply", {"chat": str(h.TEAM), "message_id": 2,
                                                  "text": "x"})
        assert len(world.messages[bot]) == 2 and len(world.messages[h.ALICE]) == 2
        assert "send" not in world.calls and "forward" not in world.calls


async def test_bot_chat_never_cached(make: Any, world: fake.FakeWorld, botapi: Any,
                                     h: Any) -> None:
    bot = botapi.bot_id
    world.add_chat(bot, "Notify bot", kind="bot", username=botapi.username)
    world.add_message(bot, "approve lunch draft")
    srv = await started(make(bot=botapi, cache_chats=(str(bot), "@alice_example")))
    assert srv.tg.pump.cached_ids == {h.ALICE}
    assert srv.tg.cache.count() == 2 and srv.tg.cache.count(bot) == 0
    await srv.tg.stop()
