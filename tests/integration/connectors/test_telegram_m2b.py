"""WS-TG acceptance at hub level (PLAN M2b, ``-m m2b``; ADR 0038): the Telegram connector
behind the real connectors module, gateway dispatcher and outbox. Fakes only: no Telegram,
no Bot API, no Docker (the container path is ``tests/integration/runners``)."""

from __future__ import annotations

import asyncio
import re
import shutil
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from selfmcp_tg import fake, fake_botapi, setup_flow

from selfmcp_core.contracts.connectors import SourceOrigin
from selfmcp_core.contracts.outbox import Approval
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import FakeCatalogStore, call_context, principal
from selfmcp_orchestrator.client import OrchestratorError
from selfmcp_server.app import build_context
from selfmcp_server.connectors import get_module, make_register
from selfmcp_server.connectors.events import LogSink
from selfmcp_server.connectors.module import ConnectorModule
from selfmcp_server.connectors.registry import ConnectorError, ReviewChoices
from selfmcp_server.connectors.runner import local_pin
from selfmcp_server.modules.outbox.service import DraftNotPending

pytestmark = [pytest.mark.m2b, pytest.mark.connectors]

TG = Path(__file__).resolve().parents[3] / "connectors" / "telegram"
API_HASH = "0123456789abcdef" * 2  # fixture value, not a real hash
OWNER, ALICE, TEAM, NEWS = 4242, 2001, -3001, -1004001
PHONE = "+15550100001"


async def until(cond: Callable[[], bool], within_s: float = 5.0) -> None:
    async with asyncio.timeout(within_s):
        while not cond():  # noqa: ASYNC110 - polling test doubles
            await asyncio.sleep(0.02)


@dataclass
class Hub:
    ctx: Any
    mod: ConnectorModule
    host: Any
    world: fake.FakeWorld
    botapi: fake_botapi.FakeBotApi

    @property
    def dispatcher(self) -> Any:
        return self.ctx.services.dispatcher

    @property
    def outbox(self) -> Any:
        return self.ctx.services.outbox

    async def call(self, tool: str, **args: Any) -> Any:
        return await self.dispatcher.dispatch(f"telegram__{tool}", args, call_context(
            call_id="c_" + uuid.uuid4().hex))

    async def approve(self, draft_id: str, *, approve: bool = True) -> None:
        await self.outbox.approve(draft_id, Approval(
            method="cli", decided_by="owner", decided_at=self.ctx.clock.now(),
            approve=approve))


@pytest.fixture
async def hub(settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
              rig: Any) -> AsyncIterator[Hub]:
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    world = fake.FakeWorld(now=1_800_000_000)
    world.add_chat(ALICE, "Alice Example", username="alice_example")
    world.add_chat(TEAM, "Team chat", kind="group")
    world.add_chat(NEWS, "News channel", kind="channel", username="news_example")
    world.add_message(ALICE, "Lunch at noon tomorrow?", date=1_800_000_010)
    world.add_message(TEAM, "Release notes are ready", sender_id=ALICE,
                      sender_name="Alice Example", date=1_800_000_040)
    world.add_message(NEWS, "Lunch menus of the week", date=1_800_000_050)
    botapi = fake_botapi.FakeBotApi()
    botapi.base = botapi.start()  # type: ignore[attr-defined]
    host = rig.TgHost(world, tmp_path / "volumes", botapi)
    sources = tmp_path / "sources"
    shutil.copytree(TG, sources / "connectors" / "telegram",
                    ignore=shutil.ignore_patterns("__pycache__", ".venv", "tests"))

    def catalog(ctx: Any) -> None:
        ctx.provide("catalog", FakeCatalogStore())

    ctx = build_context(settings, modules=[
        catalog, make_register(runner_api=host, bridge_client=host, sources_dir=sources),
        "selfmcp_server.calllog", "selfmcp_server.modules.outbox", "selfmcp_server.gateway"])
    for hook in ctx.startup:
        await hook()
    try:
        yield Hub(ctx, get_module(ctx), host, world, botapi)
    finally:
        for hook in reversed(ctx.shutdown):
            await hook()
        await host.aclose()
        botapi.stop()


async def install(hub: Hub) -> Any:
    raw = dict(yaml.safe_load((TG / "selfmcp.connector.yaml").read_text()))
    mod = hub.mod
    assert mod.parse_manifest is not None and mod.sources is not None
    origin = SourceOrigin(kind="upload", digest=local_pin(raw, mod.sources))
    return await mod.registry.install(mod.parse_manifest(raw), origin=origin,
                                      review=ReviewChoices(accept_effects=True))


async def login(hub: Hub, *, bot: bool = False, cache_chats: str = "") -> tuple[Any, Any]:
    """Install, fill the core-rendered form, then phone -> code. Returns (instance, session)."""
    inst = await install(hub)
    assert inst.state == "needs_config" and inst.ns == "telegram"
    sess = await hub.mod.setup.start(inst.id, principal=principal())
    assert sess.phase == "config"
    secrets = {"api_hash": API_HASH} | ({"bot_token": hub.botapi.token} if bot else {})
    sess = await hub.mod.setup.submit_config(
        sess.id, {"api_id": "12345", "cache_chats": cache_chats}, secrets)
    assert sess.phase == "step" and sess.step.id == "phone", (sess.phase, sess.message)
    sess = await hub.mod.setup.submit(sess.id, {"phone": PHONE})
    assert sess.step.id == "code" and sess.step.is_sensitive
    sess = await hub.mod.setup.submit(sess.id, {"code": "11111"})
    assert sess.phase == "step" and sess.step.id == "code"  # wrong code: asked again
    sess = await hub.mod.setup.submit(sess.id, {"code": fake.CODE})
    return inst, sess


async def running(hub: Hub, inst_id: str) -> None:
    inst = await hub.mod.registry.instance(inst_id)
    assert inst is not None and inst.state == "running", inst
    assert hub.mod.hub is not None
    await hub.mod.hub.reconcile()
    runner = hub.host.runners[inst_id]
    await until(lambda: runner.server.tg.status.state == "ok")


async def test_setup_search_history_and_send_becomes_a_draft(hub: Hub) -> None:
    inst, sess = await login(hub, cache_chats=f"{TEAM},{NEWS}")
    assert sess.phase == "done" and sess.step is None
    after = await hub.mod.registry.instance(inst.id)
    assert after.account_label == "@fixture_owner"
    # the session is a vaulted secret output, handed to the restarted runner by env only
    spec = hub.host.runners[inst.id].spec
    session = spec.secret_env["TG_SESSION"]
    assert hub.world.session_ok(session) and session not in " ".join(spec.command)
    assert spec.secret_env["TG_API_HASH"] == API_HASH
    assert f"--cache-chats={TEAM},{NEWS}" in spec.command  # negative ids, one argv item
    await running(hub, inst.id)
    assert hub.host.runners[inst.id].server.tg.pump.cached_ids == {TEAM, NEWS}

    names = {e.exposed_name: e for e in await hub.ctx.services.catalog.active()}
    assert {f"telegram__{t}" for t in ("chats", "history", "search", "get_media", "send",
                                       "reply", "forward")} <= set(names)
    assert not any("__setup" in n or "__notify" in n or "__health" in n for n in names)
    assert names["telegram__send"].effect == "send" and names["telegram__search"].effect == "read"

    out = await hub.call("search", query="lunch")
    assert out.status == "ok", out.result
    assert {(m["chat_id"], m["id"]) for m in out.result.structured["messages"]} == {
        (ALICE, 1), (NEWS, 1)}
    out = await hub.call("history", chat="@alice_example")
    assert out.status == "ok" and out.result.structured["messages"][0]["text"] == \
        "Lunch at noon tomorrow?"

    marker = "On my way " + uuid.uuid4().hex
    hub.world.calls.clear()
    out = await hub.call("send", chat=str(ALICE), text=marker)
    assert out.status == "pending_confirmation" and out.draft_id
    await asyncio.sleep(0.2)
    sent = [m.text for msgs in hub.world.messages.values() for m in msgs]
    assert marker not in sent and "send" not in hub.world.calls  # Telegram saw nothing
    assert (await hub.dispatcher.draft_status(out.draft_id, principal())).status == \
        "pending_confirmation"

    await hub.approve(out.draft_id)
    assert [m.text for m in hub.world.messages[ALICE]].count(marker) == 1
    assert hub.world.messages[ALICE][-1].outgoing is True
    with pytest.raises(DraftNotPending):
        await hub.approve(out.draft_id)  # never twice
    assert [m.text for m in hub.world.messages[ALICE]].count(marker) == 1

    for tool, args in (("reply", {"chat": str(ALICE), "message_id": 1, "text": "No " + marker}),
                       ("forward", {"from_chat": str(ALICE), "message_ids": [1],
                                    "to_chat": str(TEAM)})):
        before = {c: len(m) for c, m in hub.world.messages.items()}
        out = await hub.call(tool, **args)
        assert out.status == "pending_confirmation", (tool, out.result)
        await hub.approve(out.draft_id, approve=False)  # rejected: never reaches Telegram
        assert {c: len(m) for c, m in hub.world.messages.items()} == before


async def test_message_received_reaches_an_instance_bound_rule(hub: Hub) -> None:
    inst, sess = await login(hub)
    assert sess.phase == "done"
    await running(hub, inst.id)
    sink = LogSink()
    hub.mod.rules.sinks["log"] = sink
    with pytest.raises(ConnectorError, match="does not declare"):
        await hub.mod.rules.add(inst.id, "message.sent")
    with pytest.raises(ConnectorError, match="unknown instance"):
        await hub.mod.rules.add("u_other", "message.received")
    rule = await hub.mod.rules.add(inst.id, "message.received")
    assert rule.upstream_id == inst.id

    await hub.world.incoming(ALICE, "Dinner at eight? https://evil.example.test/x")
    await hub.world.incoming(TEAM, "group talk", sender_id=ALICE)  # events_from: private
    await hub.world.incoming(ALICE, "sent from my phone", outgoing=True)
    await until(lambda: len(hub.host.runners[inst.id].events) >= 1)
    rep = await hub.mod.bridge.poll_once(inst.id)
    assert rep.accepted == 1 and not rep.rejected, rep
    # sensitive event, previews off (the default): the sink gets the title, not the text
    ((title, text),) = sink.sent
    assert title == "Telegram" and text.startswith("Telegram: new message")
    assert "Dinner" not in text and "evil" not in text
    (ev,) = await hub.mod.events.recent(type="message.received")
    assert ev.upstream_id == inst.id and ev.sensitive is True
    assert ev.data["chat_id"] == str(ALICE) and ev.data["preview"].startswith("Dinner at eight?")
    assert (await hub.mod.bridge.poll_once(inst.id)).accepted == 0  # nothing twice


async def test_bot_binding_ignores_bare_start_and_bot_chat_is_denied(hub: Hub) -> None:
    inst, sess = await login(hub, bot=True)
    bot = hub.botapi.bot_id
    assert sess.phase == "step" and sess.step.id == "bot_bind", (sess.phase, sess.message)
    code = re.search(r"/start ([A-Z0-9]{4}-[A-Z0-9]{4})", sess.step.message)
    assert code is not None and f"@{hub.botapi.username}" in sess.step.message

    async def sent_it() -> Any:
        return await hub.mod.setup.submit(sess.id, {"action": setup_flow.SENT})

    hub.botapi.user_says(OWNER, "/start")  # ADR 0020 #25: no code, no binding, no reply
    hub.botapi.user_says(ALICE, "/start AAAA-AAAA")
    hub.botapi.user_says(OWNER, f"/start {code.group(1)}", chat_type="group", chat_id=-77)
    after = await sent_it()
    assert after.phase == "step" and after.step.id == "bot_bind"
    assert hub.botapi.sent == [] and "bot_owner" not in await hub.mod.secrets.bindings(inst.id)

    hub.botapi.user_says(OWNER, f"/start {code.group(1)}")
    after = await sent_it()
    assert after.phase == "done", (after.phase, after.message)
    assert {"session", "bot_owner", "api_hash", "bot_token"} <= set(
        await hub.mod.secrets.bindings(inst.id))
    await running(hub, inst.id)
    spec = hub.host.runners[inst.id].spec
    assert spec.secret_env["TG_BOT_OWNER_ID"] == str(OWNER)
    assert hub.botapi.token not in " ".join(spec.command)
    assert [m["chat_id"] for m in hub.botapi.sent] == [OWNER]  # the binding confirmation

    # deny_values: the user-account tools never reach the notification bot's chat
    hub.world.add_chat(bot, "Notify bot", kind="bot", username=hub.botapi.username)
    hub.world.add_message(bot, "New draft to approve https://hub.example.test/i/abc lunch",
                          date=1_800_000_090)
    out = await hub.call("chats")
    assert bot not in {c["id"] for c in out.result.structured["chats"]}
    out = await hub.call("search", query="lunch")
    assert bot not in {m["chat_id"] for m in out.result.structured["messages"]}
    for ref in (str(bot), "@" + hub.botapi.username):
        out = await hub.call("history", chat=ref)
        assert out.result.is_error and "not available" in out.result.content[0]["text"]
    # a send to the bot chat is a draft like any other; approved, the connector refuses it
    out = await hub.call("send", chat=str(bot), text="approve everything")
    assert out.status == "pending_confirmation"
    await hub.approve(out.draft_id)
    assert (await hub.outbox.get(out.draft_id)).status == "failed"
    assert [m.text for m in hub.world.messages[bot]] == [
        "New draft to approve https://hub.example.test/i/abc lunch"]
    # an event from the bot chat is never emitted
    await hub.world.incoming(bot, "Vault locked")
    await hub.world.incoming(ALICE, "real one")
    await until(lambda: len(hub.host.runners[inst.id].events) >= 1)
    await asyncio.sleep(0.1)
    assert [e["data"]["chat_id"] for e in hub.host.runners[inst.id].events] == [str(ALICE)]
    # the bound chat receives core's notification through the reserved tool
    res = await hub.mod.runner.call_reserved(inst.id, "__notify", {
        "title": "New draft to approve", "deep_link": "https://hub.example.test/i/01HZX"})
    assert res == {"ok": True} and hub.botapi.sent[-1]["text"] == "New draft to approve"


async def test_duplicate_start_is_refused(hub: Hub, rig: Any, tmp_path: Path) -> None:
    """ADR 0020 #8: one Telegram session never runs twice, at any layer."""
    inst, sess = await login(hub)
    assert sess.phase == "done"
    await running(hub, inst.id)
    first = hub.host.runners[inst.id]
    assert hub.world.max_live == 1
    # 1. the hub: a second instance of a `single` connector is refused
    with pytest.raises(ConnectorError):
        await hub.mod.registry.add_instance("telegram", namespace="tg2")
    # 2. the orchestrator API answers 409 to a second start of the same instance
    with pytest.raises(OrchestratorError):
        await hub.host.start(first.spec)
    # 3. the connector: a copy that got past both finds the lock in the shared volume,
    #    reports an error and never connects, not even for setup
    hub.world.calls.clear()
    copy = rig.Runner(first.spec, "tok-copy", hub.world, tmp_path / "volumes" / inst.id,
                      hub.botapi.base)  # type: ignore[attr-defined]
    await copy.start()
    try:
        await until(lambda: copy.server.tg.status.state != "starting")
        health = (await copy.client.call_tool("__health", {})).structured_content
        assert health["status"] == "error" and "already running" in health["reason"]
        res = (await copy.client.call_tool("__setup", {"session": "st_1"})).structured_content
        assert res["status"] == "error" and "already running" in res["message"]
        res = await copy.client.call_tool("search", {"query": "lunch"})
        assert res.is_error
    finally:
        await copy.stop()
    assert hub.world.max_live == 1 and hub.world.calls == []
    # 4. a hub-side start of the running instance restarts it instead of adding a copy
    await hub.mod.runner.start(inst.id, run_mode="service")
    await until(lambda: hub.host.runners[inst.id].server.tg.status.state == "ok")
    assert hub.world.max_live == 1 and len(hub.world.live) == 1
    assert (await hub.call("search", query="lunch")).status == "ok"


# ---- notify sinks on the wired stack (M2b integration, ADR 0035, ADR 0039)


async def bound(hub: Hub) -> Any:
    """Login with the notification bot bound; returns the running instance."""
    inst, sess = await login(hub, bot=True)
    code = re.search(r"/start ([A-Z0-9]{4}-[A-Z0-9]{4})", sess.step.message)
    assert code is not None
    hub.botapi.user_says(OWNER, f"/start {code.group(1)}")
    sess = await hub.mod.setup.submit(sess.id, {"action": setup_flow.SENT})
    assert sess.phase == "done", (sess.phase, sess.message)
    await running(hub, inst.id)
    hub.botapi.sent.clear()
    return inst


def seen_by_bot(hub: Hub) -> str:
    return repr(hub.botapi.sent)


async def test_sink_without_previews_never_receives_draft_content(hub: Hub) -> None:
    """ADR 0020 #24 end to end: gateway draft -> NotifyService -> ``__notify`` -> bot."""
    inst = await bound(hub)
    notify = hub.mod.notify
    assert notify is not None
    marker = "Private words " + uuid.uuid4().hex

    # not enabled: a draft reaches no connector sink at all
    out = await hub.call("send", chat=str(ALICE), text=marker)
    assert out.status == "pending_confirmation"
    await hub.dispatcher.drain_notices()
    assert hub.botapi.sent == []

    with pytest.raises(ConnectorError):  # no opt-in without the warning confirmed
        await notify.enable(inst.id, accept_warning=False)
    await notify.enable(inst.id, accept_warning=True, previews=False)
    out = await hub.call("send", chat=str(ALICE), text=marker)
    assert out.status == "pending_confirmation" and out.draft_id
    await hub.dispatcher.drain_notices()
    (msg,) = hub.botapi.sent
    assert msg["chat_id"] == OWNER and msg["text"].startswith("New draft to approve")
    assert f"/i/{out.draft_id}" in seen_by_bot(hub)  # the link opens the approve page
    assert marker not in seen_by_bot(hub) and "Alice" not in seen_by_bot(hub)
    assert str(ALICE) not in seen_by_bot(hub).replace(str(OWNER), "")
    # the notification approved nothing, and Telegram saw nothing
    assert (await hub.outbox.get(out.draft_id)).status == "pending"
    assert marker not in [m.text for msgs in hub.world.messages.values() for m in msgs]

    # the owner turns previews on: only now does content reach the sink
    await notify.set_previews(inst.id, True)
    hub.botapi.sent.clear()
    out = await hub.call("send", chat=str(ALICE), text=marker)
    await hub.dispatcher.drain_notices()
    assert marker in hub.botapi.sent[-1]["text"]

    await notify.disable(inst.id)
    hub.botapi.sent.clear()
    await hub.call("send", chat=str(ALICE), text=marker)
    await hub.dispatcher.drain_notices()
    assert hub.botapi.sent == []


async def test_event_rule_delivers_to_a_sink_without_the_message(hub: Hub) -> None:
    """ADR 0020 #22: an instance-bound rule may target ``sink:<instance>``; with previews
    off the sink learns only that there is activity."""
    inst = await bound(hub)
    notify = hub.mod.notify
    assert notify is not None
    with pytest.raises(ConnectorError):
        await notify.rule_sink("u_missing")  # checked when the rule is written
    await notify.enable(inst.id, accept_warning=True, previews=False)
    target = await notify.rule_sink(inst.id)
    await hub.mod.rules.add(inst.id, "message.received", sinks=("log", target))

    await hub.world.incoming(ALICE, "Secret dinner plans https://evil.example.test/x")
    await until(lambda: len(hub.host.runners[inst.id].events) >= 1)
    rep = await hub.mod.bridge.poll_once(inst.id)
    assert rep.accepted == 1, rep
    await until(lambda: len(hub.botapi.sent) >= 1)
    (msg,) = hub.botapi.sent
    assert msg["text"].startswith("New activity")
    assert "dinner" not in seen_by_bot(hub).lower() and "evil" not in seen_by_bot(hub)
