"""Service mode: ``message.received`` events, catch-up, the search cache, no overlap."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from selfmcp_tg import fake, state, watcher

from selfmcp_connector_sdk import bridge

pytestmark = [pytest.mark.m2b, pytest.mark.connectors]


async def _until(cond: Any) -> None:
    async with asyncio.timeout(3):
        while not cond():  # noqa: ASYNC110 - polling test doubles
            await asyncio.sleep(0.01)


async def ready(srv: Any) -> None:
    await _until(lambda: srv.tg.status.state != "starting")
    assert srv.tg.status.state == "ok", srv.tg.status


async def test_incoming_message_becomes_event(make: Any, world: fake.FakeWorld, events: Any,
                                              h: Any) -> None:
    srv = make(watch=True)
    async with Client(srv) as c:
        await ready(srv)
        await world.incoming(h.ALICE, "x" * 400)
        await world.incoming(h.BOB, "", media=fake.A.Media(kind="photo"), blob=b"p")
        got = await events.wait(2)
        assert events.items[0][0] == "message.received"
        assert got[0] == {"chat": "Alice Example", "chat_id": str(h.ALICE), "message_id": 3,
                          "from": "Alice Example", "preview": "x" * 280}
        assert got[1]["preview"] == "[photo]"
        health = await h.call(c, "__health")
        assert health["status"] == "ok" and health["emitted"] == 2
        assert health["account"] == "@fixture_owner" and health["egress"] == "ok"


async def test_event_fits_the_declared_schema(make: Any, world: fake.FakeWorld, events: Any,
                                              h: Any) -> None:
    import yaml

    decl = yaml.safe_load((Path(__file__).parents[1] / "selfmcp.connector.yaml").read_text())
    ev = decl["events"][0]
    assert ev["type"] == watcher.EVENT_TYPE and ev["sensitive"] is True
    world.add_chat(2500, "T" * 300)
    srv = make(watch=True)
    async with Client(srv):
        await ready(srv)
        await world.incoming(2500, "y" * 5000, sender_name="S" * 300)
        (data,) = await events.wait(1)
    props = ev["schema"]["properties"]
    assert set(data) <= set(props)
    for key, value in data.items():
        if props[key]["type"] == "string":
            assert isinstance(value, str) and len(value) <= props[key]["maxLength"]
        else:
            assert isinstance(value, int)
    assert len(json.dumps(data)) < 16 * 1024


async def test_scope_outgoing_and_bot_chat_emit_nothing(make: Any, world: fake.FakeWorld,
                                                        events: Any, botapi: Any,
                                                        h: Any) -> None:
    bot = botapi.bot_id
    world.add_chat(bot, "Notify bot", kind="bot")
    srv = make(watch=True, bot=botapi)  # events_from: private (the default)
    async with Client(srv):
        await ready(srv)
        await world.incoming(h.TEAM, "group talk", sender_id=h.ALICE)
        await world.incoming(h.NEWS, "channel post")
        await world.incoming(h.ALICE, "sent from my phone", outgoing=True)
        await world.incoming(bot, "New draft to approve")
        await world.incoming(h.TEAM, "from the bot in a group", sender_id=bot)
        await world.incoming(h.BOB, "private one")
        got = await events.wait(1)
        await asyncio.sleep(0.05)
    assert [d["preview"] for d in got] == ["private one"] and len(events.items) == 1

    events.items.clear()
    srv = make(watch=True, events_from="groups")
    async with Client(srv):
        await ready(srv)
        await world.incoming(h.TEAM, "group talk 2", sender_id=h.ALICE)
        await world.incoming(h.NEWS, "channel post 2")
        got = await events.wait(1)
        await asyncio.sleep(0.05)
    assert [d["preview"] for d in got] == ["group talk 2"] and len(events.items) == 1


async def test_catch_up_after_restart_from_volume_state(make: Any, world: fake.FakeWorld,
                                                        events: Any, tmp_path: Path,
                                                        h: Any) -> None:
    srv = make(watch=True)
    async with Client(srv):
        await ready(srv)  # first start: baseline only, the old messages emit nothing
        await world.incoming(h.ALICE, "while running")
        await events.wait(1)
        await asyncio.sleep(0.05)
    saved = json.loads((tmp_path / "state" / "tg-state.json").read_text())
    assert saved == {"account_id": 1000, "updates": {"pts": 1}}
    text = (tmp_path / "state" / "tg-state.json").read_text()
    assert h.SESSION not in text and "while running" not in text  # counters only

    await world.incoming(h.ALICE, "missed 1")  # the service is down
    await world.incoming(h.BOB, "missed 2")
    srv = make(watch=True)
    async with Client(srv):
        await ready(srv)
        got = await events.wait(3)
        await world.incoming(h.ALICE, "live again")
        got = await events.wait(4)
        await asyncio.sleep(0.05)
    assert [d["preview"] for d in got] == ["while running", "missed 1", "missed 2",
                                           "live again"]  # nothing lost, nothing twice
    assert json.loads((tmp_path / "state" / "tg-state.json").read_text())["updates"] == {
        "pts": 4}


async def test_refused_events_are_retried_not_lost(make: Any, world: fake.FakeWorld,
                                                   events: Any, tmp_path: Path, h: Any) -> None:
    srv = make(watch=True)
    async with Client(srv) as c:
        await ready(srv)
        events.fail = bridge.BridgeError("429")
        await world.incoming(h.ALICE, "kept")
        await h.until(lambda: srv.tg.health()["status"] == "degraded")
        assert (await h.call(c, "__health"))["status"] == "degraded"
        # counters are not written while an event is still waiting
        assert json.loads((tmp_path / "state" / "tg-state.json").read_text())["updates"] == {
            "pts": 0}
        events.fail = None
        got = await events.wait(1)
        await h.until(lambda: srv.tg.health()["status"] == "ok")
        assert [d["preview"] for d in got] == ["kept"]
        events.fail = ValueError("too large")  # core can never take it: dropped, not retried
        failed = srv.tg.status.emit_failed
        await world.incoming(h.ALICE, "dropped")
        await h.until(lambda: srv.tg.status.emit_failed > failed)
        events.fail = None
        await world.incoming(h.ALICE, "after")
        assert [d["preview"] for d in await events.wait(2)] == ["kept", "after"]


async def test_counters_never_pass_an_event_that_did_not_go_out(
        make: Any, world: fake.FakeWorld, events: Any, tmp_path: Path, h: Any) -> None:
    """A long backlog or a stop with queued events: saved counters stay behind (ADR 0038 #3)."""
    state_file = tmp_path / "state" / "tg-state.json"
    srv = make(watch=True)
    async with Client(srv):
        await ready(srv)
        gate = asyncio.Event()

        async def slow(type: str, data: Any) -> None:
            await gate.wait()
            events.items.append((type, dict(data)))

        srv.tg.pump.emit = slow
        for i in range(5):
            await world.incoming(h.ALICE, f"backlog {i}")
        await asyncio.sleep(0.05)  # however long the backlog takes, nothing is saved
        srv.tg.pump.flush()
        assert json.loads(state_file.read_text())["updates"] == {"pts": 0}
    # stopped with five events queued or in flight: the counters still say "nothing seen"
    assert json.loads(state_file.read_text())["updates"] == {"pts": 0} and events.items == []
    srv = make(watch=True)
    async with Client(srv):
        await ready(srv)
        got = await events.wait(5)  # all five are repeated after the restart
        await h.until(lambda: json.loads(state_file.read_text())["updates"] == {"pts": 5})
    assert [d["preview"] for d in got] == [f"backlog {i}" for i in range(5)]


async def test_second_copy_cannot_run_setup(make: Any, world: fake.FakeWorld) -> None:
    """ADR 0020 #8 / ADR 0038 #4: without the instance lock nothing connects, setup included."""
    first = make()
    assert await first.tg.start() is True
    for session in (first.tg.settings.session, ""):  # logged in or not: no difference
        second = make(session=session)
        world.calls.clear()
        async with Client(second) as c:
            r = (await c.call_tool("__setup", {"session": "st_1"})).structured_content
            assert r["status"] == "error" and "already running" in r["message"]
            r = (await c.call_tool("__setup", {"session": "st_1", "step": "phone",
                                               "answers": {"phone": "+15550100001"}}
                                   )).structured_content
            assert r["status"] == "error" and "already running" in r["message"]
        assert second.flows.flows == {} and world.max_live == 1 and world.calls == []
    await first.tg.stop()
    async with Client(make(session="")) as c:  # the first copy is gone: setup works again
        r = (await c.call_tool("__setup", {"session": "st_1"})).structured_content
        assert r["status"] == "need_input"


async def test_duplicate_start_refused(make: Any, world: fake.FakeWorld, tmp_path: Path) -> None:
    """Two processes on one session get the session killed by Telegram (ADR 0020 #8)."""
    first, second = make(), make()
    assert await first.tg.start() is True
    assert await second.tg.start() is False
    assert second.tg.health()["status"] == "error"
    assert "already running" in second.tg.health()["reason"]
    assert second.tg.adapter is None and world.max_live == 1
    await first.tg.stop()
    assert await second.tg.start() is True  # stop -> start is fine
    await second.tg.stop()
    assert world.max_live == 1
    lock = state.InstanceLock(tmp_path / "state" / "instance.lock")
    lock.acquire()
    lock.acquire()  # idempotent for the holder
    lock.release()


async def test_cached_chats_search_locally(make: Any, world: fake.FakeWorld, h: Any) -> None:
    srv = make(watch=True, cache_chats=("@alice_example", "@gone_example"))
    async with Client(srv) as c:
        await ready(srv)  # the unknown chat is skipped, the rest still works
        assert srv.tg.cache.count(h.ALICE) == 2
        await world.incoming(h.ALICE, "Dinner instead of lunch?")
        await world.incoming(h.BOB, "lunch? not cached")
        await h.until(lambda: srv.tg.cache.count() >= 3)
        world.calls.clear()
        r = await h.call(c, "search", {"query": "LUNCH", "chat": str(h.ALICE)})
        assert sorted(m["id"] for m in r["messages"]) == [1, 3]
        assert "search" not in world.calls  # answered from the volume, no Telegram call
        r = await h.call(c, "search", {"query": "lunch"})
        keys = [(m["chat_id"], m["id"]) for m in r["messages"]]
        assert len(keys) == len(set(keys)) == 4  # server hits + cache hits, no duplicates
        assert srv.tg.cache.search("100%_", chat_ids=[h.ALICE], limit=5) == []


async def test_chat_removed_from_cache_chats_is_deleted(make: Any, world: fake.FakeWorld,
                                                        h: Any) -> None:
    srv = make(cache_chats=("@alice_example", str(h.BOB)))
    assert await srv.tg.start() is True
    assert (srv.tg.cache.count(h.ALICE), srv.tg.cache.count(h.BOB)) == (2, 1)
    await srv.tg.stop()

    world.flood_next = 30  # Telegram cannot say which chats these are: nothing is deleted
    srv = make(cache_chats=("@alice_example",))
    assert await srv.tg.start() is True
    assert srv.tg.cache.count() == 3
    await srv.tg.stop()

    srv = make(cache_chats=("@alice_example", "@gone_example"))  # Bob opted out
    assert await srv.tg.start() is True
    assert (srv.tg.cache.count(h.ALICE), srv.tg.cache.count(h.BOB)) == (2, 0)
    await srv.tg.stop()

    srv = make()  # nothing opted in any more: no plain text stays in the volume
    assert await srv.tg.start() is True
    assert srv.tg.cache.count() == 0
    await srv.tg.stop()


async def test_other_account_wipes_counters_and_cache(make: Any, world: fake.FakeWorld,
                                                      tmp_path: Path, h: Any) -> None:
    srv = make(cache_chats=("@alice_example",))
    assert await srv.tg.start() is True
    assert srv.tg.cache.count() == 2
    await srv.tg.stop()
    world.account = fake.A.Account(id=1001, name="Second Fixture")
    await world.incoming(h.BOB, "for the first account")
    srv = make()
    assert await srv.tg.start() is True
    assert srv.tg.cache.count() == 0
    assert srv.tg.adapter.delivered == []  # no catch-up with another account's counters
    await srv.tg.stop()


def test_cache_is_bounded(tmp_path: Path) -> None:
    cache = state.MessageCache(tmp_path / "c.sqlite3", max_rows=3)
    msgs = [fake.A.Message(id=i, chat_id=1, chat_title="c", sender_id=1, sender_name="s",
                           text=f"m{i}", date=i) for i in range(1, 6)]
    cache.add(msgs)
    assert cache.count() == 3
    assert [m.id for m in cache.search("m", chat_ids=[1], limit=10)] == [5, 4, 3]
    cache.forget_chat(1)
    assert cache.count() == 0


async def test_stale_egress_list_reported(make: Any, world: fake.FakeWorld) -> None:
    world.dc_address = "203.0.113.9"  # a datacenter address outside the shipped ranges
    srv = make()
    assert await srv.tg.start() is True
    health = srv.tg.health()
    assert health["egress"] == "stale" and health["status"] == "degraded"
    await srv.tg.stop()


async def test_file_driven_world(tmp_path: Path) -> None:
    """``--adapter fake --fake-data``: what an integration stack runs in a runner."""
    data = tmp_path / "world.json"
    data.write_text(json.dumps({
        "chats": [{"id": 2001, "title": "Alice Example", "username": "alice_example"}],
        "messages": [{"chat_id": 2001, "text": "hello"}]}))
    world = fake.FakeWorld.from_file(data)
    assert world.session_ok("fxtg_anything") and not world.session_ok("other")
    seen: list[str] = []

    async def handler(m: Any) -> None:
        seen.append(m.text)

    ad = fake.FakeAdapter(world, "fxtg_anything")
    await ad.connect()
    await ad.start_updates(None, handler)
    inbox = tmp_path / "world.json.inbox"
    task = asyncio.create_task(world.follow_inbox(inbox, interval_s=0.01))
    inbox.write_text(json.dumps({"chat_id": 2001, "text": "from the inbox"}) + "\n")
    await _until(lambda: bool(seen))
    task.cancel()
    assert seen == ["from the inbox"]
