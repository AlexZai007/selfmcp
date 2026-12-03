"""Notify sinks, core side (PLAN M2b WS-Notify; ARCH §7.3; ADR 0020 #22, #24)."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
import typer
from mcp.server.mcpserver import MCPServer
from selfmcp_connectors_test_support import IMAGE, PASTE, FakeOrchestrator, manifest
from typer.testing import CliRunner

from selfmcp_core.clock import FrozenClock
from selfmcp_server.connectors import notify
from selfmcp_server.connectors.module import ConnectorModule
from selfmcp_server.connectors.notify import (
    ENABLE_WARNING,
    TITLES,
    BadDeepLink,
    Notification,
    NotifyRefused,
    NotifyService,
)
from selfmcp_server.connectors.notify.cli import add_notify_commands
from selfmcp_server.connectors.notify.model import PREVIEW_CHARS, check_deep_link
from selfmcp_server.connectors.notify.service import RATE_MAX

pytestmark = [pytest.mark.m2b, pytest.mark.connectors]

BASE = "https://hub.example.test"
DRAFT_TEXT = "Meet me at the old pier at nine, bring the blue folder"


def recording_sink(answer: Any = None) -> MCPServer:
    """A connector with the reserved ``__notify`` tool that records what core sent."""
    srv = MCPServer("fx-sink", version="0.1.0")
    srv.got = []  # type: ignore[attr-defined]

    @srv.tool(name="__notify", description="Reserved: notification from core.")
    def notify_tool(title: str, deep_link: str, preview: str | None = None) -> dict[str, Any]:
        args = {"title": title, "deep_link": deep_link}
        if preview is not None:
            args["preview"] = preview
        srv.got.append(args)  # type: ignore[attr-defined]
        return {"ok": True} if answer is None else answer

    return srv


async def add_sink(mod: ConnectorModule, orch: FakeOrchestrator, cid: str = "pager", *,
                   origin: Any = PASTE, answer: Any = None, **kw: Any) -> tuple[str, Any]:
    inst = await mod.registry.install(manifest(cid, provides=["notify"], **kw),
                                      origin=origin)
    srv = recording_sink(answer)
    orch.servers[inst.id] = srv
    return inst.id, srv


@pytest.fixture
def svc(mod: ConnectorModule, orch: FakeOrchestrator, clock: FrozenClock) -> NotifyService:
    return notify.attach(mod, caller=orch, clock=clock)


async def test_provides_notify_alone_delivers_nothing(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    iid, srv = await add_sink(mod, orch)
    got = await svc.draft_created("d_1", preview=DRAFT_TEXT)
    assert [d.sink for d in got] == ["log"]
    assert srv.got == [] and orch.calls == []
    opts = await svc.options()
    assert opts == [{"instance": iid, "title": "Pager", "trust": opts[0]["trust"],
                     "state": opts[0]["state"], "enabled": False, "previews": False,
                     "previews_default": False, "warning": ENABLE_WARNING}]


async def test_enable_needs_the_warning_confirmed(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    iid, _ = await add_sink(mod, orch)
    with pytest.raises(NotifyRefused, match="will learn when you have drafts"):
        await svc.enable(iid, accept_warning=False)
    inst = await mod.registry.instance(iid)
    assert inst is not None and not inst.notify_enabled
    await svc.enable(iid, accept_warning=True)
    rows = await mod.registry.store.audit_rows(upstream_id=iid)
    assert [r.detail for r in rows if r.action == "notify.enabled"] == [{"previews": False}]


async def test_only_notify_providers_can_be_sinks(
        mod: ConnectorModule, svc: NotifyService) -> None:
    plain = await mod.registry.install(manifest("plain"), origin=PASTE)
    with pytest.raises(NotifyRefused, match="cannot deliver"):
        await svc.enable(plain.id, accept_warning=True)
    with pytest.raises(NotifyRefused, match="unknown instance"):
        await svc.enable("u_nope", accept_warning=True)
    assert await svc.options() == []


async def test_previews_prechecked_only_for_first_party(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    third, _ = await add_sink(mod, orch, "pager", origin=PASTE)
    first, _ = await add_sink(mod, orch, "corebot", origin=IMAGE)
    a = await svc.enable(third, accept_warning=True)
    b = await svc.enable(first, accept_warning=True)
    assert b.trust == "first_party" and a.trust != "first_party"
    assert (a.notify_previews, b.notify_previews) == (False, True)
    c = await svc.enable(first, accept_warning=True, previews=False)  # owner unchecks
    assert not c.notify_previews


async def test_sink_without_previews_never_gets_draft_content(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService,
        caplog: pytest.LogCaptureFixture) -> None:
    """ADR 0020 #24 (PLAN M2b acceptance)."""
    off, off_srv = await add_sink(mod, orch, "pager")
    on, on_srv = await add_sink(mod, orch, "chat")
    await svc.enable(off, accept_warning=True)
    await svc.enable(on, accept_warning=True, previews=True)
    with caplog.at_level(logging.INFO):
        got = await svc.draft_created("d_42", preview=DRAFT_TEXT)
    link = f"{BASE}/i/d_42"
    assert off_srv.got == [{"title": TITLES["draft.created"], "deep_link": link}]
    assert on_srv.got == [{"title": TITLES["draft.created"], "deep_link": link,
                           "preview": DRAFT_TEXT}]
    assert {d.sink: (d.ok, d.with_preview) for d in got} == {
        "log": (True, False), off: (True, False), on: (True, True)}
    # the log sink never carries content either
    assert all(m.preview is None for m in svc.log_sink.delivered)
    assert "old pier" not in caplog.text
    # turning previews off again stops content at once
    await svc.set_previews(on, False)
    await svc.draft_created("d_43", preview=DRAFT_TEXT)
    assert "preview" not in on_srv.got[-1]


async def test_titles_are_core_written_and_links_are_own_pages(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    iid, srv = await add_sink(mod, orch)
    await svc.enable(iid, accept_warning=True, previews=True)
    await svc.draft_expiring("d_1")
    await svc.draft_expired("d_1")
    await svc.vault_locked()
    await svc.connector_error(iid)
    assert [(m["title"], m["deep_link"]) for m in srv.got] == [
        ("A draft expires soon", f"{BASE}/i/d_1"),
        ("A draft expired unsent", f"{BASE}/i/d_1"),
        ("Vault locked", f"{BASE}/"),
        ("A connector needs attention", f"{BASE}/c/{iid}/setup")]
    assert all("preview" not in m for m in srv.got)
    for bad in ("https://evil.example.test/i/d_1", f"{BASE}/i/d_1?next=//evil.example.test",
                f"{BASE}/i/d_1#x", f"{BASE}/i/../admin", "http://hub.example.test/i/d_1",
                "https://hub.example.test@evil.example.test/i/d_1", f"{BASE}/other/d_1",
                "javascript:alert(1)", ""):
        with pytest.raises(BadDeepLink):
            await svc.notify(Notification("draft.created", bad))
    assert check_deep_link(BASE, f"{BASE}/panel/activity")
    assert len(srv.got) == 4


async def test_preview_is_one_line_defanged_capped_and_scrubbed(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    iid, srv = await add_sink(mod, orch)
    await svc.enable(iid, accept_warning=True, previews=True)
    mod.scrubber.add_permanent(iid, "planted-sink-secret-value")
    text = ("Pay at https://pay.example.test/x now\nkey planted-sink-secret-value\x07 "
            + "z" * 400)
    await svc.draft_created("d_9", preview=text)
    pv = srv.got[0]["preview"]
    assert "https://" not in pv and "pay[.]example[.]test/x" in pv
    assert "planted-sink-secret-value" not in pv
    assert "\n" not in pv and "\x07" not in pv and len(pv) <= PREVIEW_CHARS


async def test_failing_sink_does_not_block_the_others(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    lying, lying_srv = await add_sink(mod, orch, "liar", answer={"ok": "yes",
                                                                 "message": "pwned"})
    dead, _ = await add_sink(mod, orch, "dead")
    good, good_srv = await add_sink(mod, orch, "good")
    for iid in (lying, dead, good):
        await svc.enable(iid, accept_warning=True)
    del orch.servers[dead]  # the runner is gone: call_reserved raises
    got = {d.sink: d for d in await svc.draft_created("d_1")}
    assert got[good].ok and len(good_srv.got) == 1
    assert len(lying_srv.got) == 1  # it was called; its odd answer is not a delivery
    assert not got[lying].ok and got[lying].error == "the sink did not confirm delivery"
    assert not got[dead].ok and "KeyError" in (got[dead].error or "")
    assert "pwned" not in repr(got)


async def test_disabled_removed_or_not_serving_sinks_get_nothing(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    iid, srv = await add_sink(mod, orch)
    await svc.enable(iid, accept_warning=True)
    await mod.registry.set_state(iid, "error", reason="crashed")
    assert [d.sink for d in await svc.vault_locked()] == ["log"]
    assert (await svc.test(iid)).error == "state_error"
    await mod.registry.set_state(iid, "stopped")
    assert (await svc.test(iid)).ok and srv.got[-1]["title"] == TITLES["test"]
    await svc.disable(iid)
    assert [d.sink for d in await svc.vault_locked()] == ["log"]
    with pytest.raises(NotifyRefused, match="not enabled"):
        await svc.test(iid)
    assert len(srv.got) == 1


async def test_update_that_drops_provides_ends_delivery(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    iid, srv = await add_sink(mod, orch)
    await svc.enable(iid, accept_warning=True)
    store: Any = mod.registry.store
    conn = store.conns["pager"]
    store.conns["pager"] = replace(conn, manifest_json={**conn.manifest_json, "provides": []})
    assert [d.sink for d in await svc.vault_locked()] == ["log"]
    assert srv.got == []


async def test_rate_limit_per_sink(mod: ConnectorModule, orch: FakeOrchestrator,
                                   svc: NotifyService, clock: FrozenClock) -> None:
    iid, srv = await add_sink(mod, orch)
    await svc.enable(iid, accept_warning=True)
    for i in range(RATE_MAX + 5):
        await svc.draft_created(f"d_{i}")
    assert len(srv.got) == RATE_MAX
    last = await svc.draft_created("d_x")
    assert [(d.sink, d.error) for d in last if not d.ok] == [(iid, "rate_limited")]
    clock.advance(timedelta(seconds=61))
    await svc.draft_created("d_y")
    assert len(srv.got) == RATE_MAX + 1


async def test_no_runner_means_log_only(mod: ConnectorModule, orch: FakeOrchestrator) -> None:
    svc = NotifyService(mod.registry, base_url=BASE, caller=None)
    iid, _ = await add_sink(mod, orch)
    await svc.enable(iid, accept_warning=True)
    got = {d.sink: d for d in await svc.vault_locked()}
    assert got["log"].ok and got[iid].error == "no_runner"


# ---------------------------------------------------------------- owner rules on events


async def _source(mod: ConnectorModule, ns: str) -> str:
    m = manifest("ev", instances="multiple",
                 run={"mode": "service", "limits": {"memory_mb": 64}},
                 events=[{"type": "msg.in", "sensitive": True}])
    if await mod.registry.connector("ev") is None:
        return (await mod.registry.install(m, origin=PASTE, namespace=ns)).id
    return (await mod.registry.add_instance("ev", namespace=ns)).id


async def test_event_rule_reaches_connector_sink_bound_to_instance(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    a, b = await _source(mod, "ev_a"), await _source(mod, "ev_b")
    sink, srv = await add_sink(mod, orch)
    await svc.enable(sink, accept_warning=True, previews=True)
    await mod.registry.store.update_instance(a, notify_previews=True)
    await mod.rules.add(a, "msg.in", sinks=("log", f"sink:{sink}"))
    ev = [{"type": "msg.in", "data": {"preview": "see https://x.example.test/a"}}]
    await mod.events.ingest(b, ev)  # same type, other instance: ignored (#22)
    assert srv.got == []
    await mod.events.ingest(a, ev)
    assert srv.got == [{"title": "New activity", "deep_link": f"{BASE}/panel/activity",
                        "preview": srv.got[0]["preview"]}]
    assert "https://" not in srv.got[0]["preview"] and "x[.]example" in srv.got[0]["preview"]
    assert len(mod.rules.sinks["log"].sent) == 1  # type: ignore[attr-defined]
    # previews off on the sink: the event text stays in core
    await svc.set_previews(sink, False)
    await mod.events.ingest(a, ev)
    assert srv.got[-1] == {"title": "New activity", "deep_link": f"{BASE}/panel/activity"}


async def test_rule_to_a_sink_that_is_not_enabled_or_broken_never_raises(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    a = await _source(mod, "ev_a")
    sink, srv = await add_sink(mod, orch)
    await mod.rules.add(a, "msg.in", sinks=(f"sink:{sink}", "sink:u_missing"))
    rep = await mod.events.ingest(a, [{"type": "msg.in", "data": {"preview": "hi"}}])
    assert rep.accepted == 1 and srv.got == []
    assert (await svc.rule_deliver(sink, "x")).error == "not_enabled"
    with pytest.raises(Exception, match="unknown sinks"):
        await mod.rules.add(a, "msg.in", sinks=("pager",))


# ---------------------------------------------------------------- CLI


def test_cli_enable_asks_for_the_warning(mod: ConnectorModule, orch: FakeOrchestrator,
                                         clock: FrozenClock) -> None:
    import asyncio
    import json

    svc = notify.attach(mod, caller=orch, clock=clock)
    iid, srv = asyncio.run(add_sink(mod, orch))
    app = typer.Typer()
    add_notify_commands(app, lambda fn: asyncio.run(fn(svc)),
                        lambda o: typer.echo(json.dumps(o, default=str)))
    run = CliRunner()
    r = run.invoke(app, ["notify-enable", iid], input="n\n")
    assert r.exit_code == 1 and "will learn when you have drafts" in r.output
    assert not asyncio.run(svc.options())[0]["enabled"]
    r = run.invoke(app, ["notify-enable", iid, "--yes"])
    assert r.exit_code == 0 and json.loads(r.stdout) == {
        "instance": iid, "enabled": True, "previews": False}
    r = run.invoke(app, ["notify-test", iid])
    assert json.loads(r.stdout)["ok"] is True and srv.got[0]["title"] == TITLES["test"]
    assert json.loads(run.invoke(app, ["notify-list"]).stdout)[0]["enabled"] is True
    assert run.invoke(app, ["notify-disable", iid]).exit_code == 0
    assert not asyncio.run(svc.options())[0]["enabled"]


# ---------------------------------------------------------------- review fixes (ADR 0035)


async def test_reenable_keeps_the_owners_preview_choice(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    first, _ = await add_sink(mod, orch, "corebot", origin=IMAGE)
    assert (await svc.enable(first, accept_warning=True)).notify_previews  # trust default
    await svc.set_previews(first, False)
    again = await svc.enable(first, accept_warning=True)  # e.g. ``notify-enable --yes``
    assert again.notify_enabled and not again.notify_previews
    # after a disable the next enable is a first enable again
    await svc.disable(first)
    assert (await svc.enable(first, accept_warning=True)).notify_previews
    third, _ = await add_sink(mod, orch, "pager")
    await svc.enable(third, accept_warning=True, previews=True)
    assert (await svc.enable(third, accept_warning=True)).notify_previews


async def test_preview_loses_bidi_and_zero_width_characters(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    iid, srv = await add_sink(mod, orch)
    await svc.enable(iid, accept_warning=True, previews=True)
    text = "pay ‮evil‬ ⁦x⁩ ht​tps://bad.example.test/a next‏"
    await svc.draft_created("d_1", preview=text)
    got = srv.got[0]["preview"]
    assert got == "pay evil x bad[.]example[.]test/a next"
    await svc.draft_created("d_2", preview="​‮")  # nothing visible: no preview
    assert "preview" not in srv.got[1]


async def test_helpers_do_not_raise_for_a_malformed_id(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    iid, srv = await add_sink(mod, orch)
    await svc.enable(iid, accept_warning=True)
    for bad in ("../panel", "d 1", "x?y=1", "a#b"):
        got = await svc.draft_created(bad, preview=DRAFT_TEXT)
        assert [(d.sink, d.ok, d.error) for d in got] == [("log", False, "bad_deep_link")]
    assert srv.got == [] and svc.log_sink.delivered == []
    with pytest.raises(BadDeepLink):  # the low-level call still refuses loudly
        await svc.notify(Notification("draft.created", f"{BASE}/i/x?y=1"))


async def test_rule_sink_name_is_validated_before_a_rule_is_written(
        mod: ConnectorModule, orch: FakeOrchestrator, svc: NotifyService) -> None:
    sink, _ = await add_sink(mod, orch)
    plain = await _source(mod, "ev_a")  # an instance without ``provides: notify``
    assert await svc.rule_sink(sink) == f"sink:{sink}"
    with pytest.raises(NotifyRefused, match="cannot deliver"):
        await svc.rule_sink(plain)
    with pytest.raises(NotifyRefused, match="unknown instance"):
        await svc.rule_sink("u_missing")


def test_local_mode_links_are_reported(mod: ConnectorModule, orch: FakeOrchestrator,
                                       clock: FrozenClock) -> None:
    import asyncio
    import json

    assert notify.attach(mod, caller=orch, clock=clock).links_note is None
    local = NotifyService(mod.registry, base_url="http://127.0.0.1:8765", caller=orch,
                          clock=clock)
    assert local.links_note and "this computer" in local.links_note
    iid, srv = asyncio.run(add_sink(mod, orch))
    app = typer.Typer()
    add_notify_commands(app, lambda fn: asyncio.run(fn(local)),
                        lambda o: typer.echo(json.dumps(o, default=str)))
    run = CliRunner()
    assert "this computer" in json.loads(
        run.invoke(app, ["notify-enable", iid, "--yes"]).stdout)["note"]
    res = json.loads(run.invoke(app, ["notify-test", iid]).stdout)
    assert res["ok"] is True and "this computer" in res["note"]  # still delivered
    assert srv.got[0]["deep_link"] == "http://127.0.0.1:8765/"
