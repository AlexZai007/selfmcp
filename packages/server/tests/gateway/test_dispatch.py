"""Dispatcher against fakes: in-memory stores, a builtin StaticToolProvider, FakeCatalogStore."""

import asyncio
import json

import pytest

from selfmcp_core.contracts import Approval, ToolResult
from selfmcp_core.scrub import default_scrubber
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import (
    FakeCatalogStore,
    StaticToolProvider,
    call_context,
    principal,
    tool_def,
)
from selfmcp_server.modules.outbox.service import DraftExpired, DraftNotPending

SECRET = "tok-Zq81-unique-secret-value"
OTHER_SECRET = "tok-Pw44-other-upstream-secret"


@pytest.fixture
def env(tmp_path, monkeypatch, support):
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    monkeypatch.setenv("SELFMCP_GATEWAY_SOFT_DEADLINE_S", "0.3")
    monkeypatch.setenv("SELFMCP_GATEWAY_HARD_TIMEOUT_S", "2")
    monkeypatch.setenv("SELFMCP_GATEWAY_MAX_RESULT_BYTES", "5000")
    monkeypatch.setenv("SELFMCP_GATEWAY_WATCH_LIST_CHANGED", "false")
    data = tmp_path / "data"
    monkeypatch.setenv("SELFMCP_GATEWAY_SECRET_BINDINGS",
                       json.dumps({"svc/token": ["u_tb"], "oth/token": ["u_oth"]}))
    support.write_dev_env(data, {"svc/token": SECRET, "oth/token": OTHER_SECRET,
                                 "loose/token": OTHER_SECRET, "tb/own": "own-value-1234567"})
    settings = Settings(env="test", use_fakes=False, data_dir=data, log_json=False)

    sent: list[dict] = []

    async def slow(args, ctx):
        await asyncio.sleep(float(args["seconds"]))
        return ToolResult.text(f"slept {args['seconds']}")

    async def echo(args, ctx):
        return ToolResult.text(json.dumps(args), structured={"args": args})

    async def big(args, ctx):
        return ToolResult.text("y" * 20000)

    async def send(args, ctx):
        sent.append(args)
        return ToolResult.text(f"sent {args.get('text')}")

    async def boom(args, ctx):
        raise RuntimeError(f"kaput {SECRET}")

    async def shown(args, ctx):  # a vault value the owner allowed (ADR 0096)
        return ToolResult(content=[{"type": "text", "text": SECRET}],
                          structured={"echo": SECRET}, revealed=True)

    tools = [
        tool_def("echo", effect="read", secret_slots=("/token",)),
        tool_def("slow", effect="read"),
        tool_def("big", effect="read"),
        tool_def("send_message", effect=None),  # unclassified -> send
        tool_def("boom", effect="read"),
        tool_def("shown", effect="read"),
    ]
    prov = StaticToolProvider("tb", tools, handlers={
        "echo": echo, "slow": slow, "big": big, "send_message": send, "boom": boom,
        "shown": shown})

    def builtin(ctx):
        ctx.add_builtin_provider(prov)

    catalog = FakeCatalogStore()
    h = support.Harness(settings, extra=[builtin], services={"catalog": catalog})
    h.sent = sent
    h.prov = prov
    h.catalog = catalog
    return h


async def test_read_call_ok_and_logged_without_args(env):
    async with env as h:
        assert "tb__echo" in h.catalog.entries
        out = await h.dispatcher.dispatch("tb__echo", {"text": "hello-plant"},
                                          call_context(via="direct", tier="pinned"))
        assert out.status == "ok" and out.upstream_id == "u_tb"
        assert "hello-plant" in out.result.content[0]["text"]
        rec = h.services.calllog.records[-1]
        assert rec.tool == "tb__echo" and rec.status == "ok" and rec.via == "direct"
        assert len(rec.args_hash) == 32 and "hello-plant" not in repr(rec)


async def test_unclassified_tool_becomes_draft_and_waits_for_approval(env):
    async with env as h:
        out = await h.dispatcher.dispatch("tb__send_message", {"to": "a", "text": "hi"},
                                          call_context())
        assert out.status == "pending_confirmation" and out.draft_id
        assert out.result.content[0]["text"].startswith("NOT SENT YET")
        assert h.sent == []  # not executed
        st = await h.dispatcher.draft_status(out.draft_id, principal())
        assert st.status == "pending_confirmation"
        ob = h.services.outbox
        await ob.approve(out.draft_id, Approval("cli", "owner-cli", ob.clock.now()))
        assert h.sent == [{"to": "a", "text": "hi"}]
        with pytest.raises(DraftNotPending):  # idempotent: never sends twice
            await ob.approve(out.draft_id, Approval("cli", "owner-cli", ob.clock.now()))
        assert len(h.sent) == 1
        st = await h.dispatcher.draft_status(out.draft_id, principal())
        assert st.status == "ok" and "SENT" in st.result.content[0]["text"]


async def test_read_only_principal_is_gated_by_effect(env):
    """Integration (ADR 0016): the dispatcher enforces the WS2 scope presets."""
    from selfmcp_server.auth.scopes import preset_scopes

    ro = principal(scopes=preset_scopes("read-only"))
    async with env as h:
        out = await h.dispatcher.dispatch("tb__echo", {"text": "ok"}, call_context(ro))
        assert out.status == "ok"
        out = await h.dispatcher.dispatch("tb__send_message", {"text": "x"},
                                          call_context(ro))
        assert out.status == "denied" and out.draft_id is None
        assert h.sent == []
        rec = h.services.calllog.records[-1]
        assert rec.status == "denied" and rec.error_code == "insufficient_scope"


async def test_rejected_draft_never_sends(env):
    async with env as h:
        out = await h.dispatcher.dispatch("tb__send_message", {"text": "x"}, call_context())
        ob = h.services.outbox
        await ob.approve(out.draft_id, Approval("cli", "o", ob.clock.now(), approve=False))
        assert h.sent == []
        assert (await h.dispatcher.draft_status(out.draft_id, principal())).status == "denied"


async def test_secret_outside_slot_is_denied(env):
    async with env as h:
        out = await h.dispatcher.dispatch(
            "tb__echo", {"text": {"$secret": "svc/token"}}, call_context())
        assert out.status == "denied" and out.result.is_error
        assert out.result.structured["error"]["code"] == "secret_not_allowed"
        assert h.prov.calls == []
        assert h.services.calllog.records[-1].error_code == "secret_not_allowed"


async def test_secret_in_slot_injected_and_scrubbed_from_result(env):
    async with env as h:
        out = await h.dispatcher.dispatch(
            "tb__echo", {"token": {"$secret": "svc/token"}}, call_context())
        assert out.status == "ok"
        assert h.prov.calls[-1][1]["token"] == SECRET  # the upstream got the value
        dumped = json.dumps([out.result.content, out.result.structured])
        assert SECRET not in dumped and "[redacted]" in dumped


async def test_send_draft_keeps_refs_not_values(env):
    async with env as h:
        entry = h.catalog.entries["tb__send_message"]
        entry.secret_slots = ["/token"]
        out = await h.dispatcher.dispatch(
            "tb__send_message", {"token": {"$secret": "svc/token"}, "text": "t"},
            call_context())
        assert out.status == "pending_confirmation"
        ob = h.services.outbox
        row = ob.store.rows[out.draft_id]
        assert SECRET.encode() not in row.args_ct and b"svc/token" not in row.args_ct
        await ob.approve(out.draft_id, Approval("cli", "o", ob.clock.now()))
        assert h.sent[-1]["token"] == SECRET  # re-injected at execution


async def test_vault_locked(env):
    async with env as h:
        h.services.secrets.locked = True
        out = await h.dispatcher.dispatch(
            "tb__echo", {"token": {"$secret": "svc/token"}}, call_context())
        assert out.status == "vault_locked"


async def test_hallucinated_name(env):
    async with env as h:
        out = await h.dispatcher.dispatch("zz__made_up_tool", {}, call_context())
        assert out.status == "hallucinated" and out.result.is_error
        rec = h.services.calllog.records[-1]
        assert rec.status == "hallucinated" and rec.tool == "zz__made_up_tool"
        out = await h.dispatcher.dispatch("echo", {"text": "x"}, call_context())
        assert out.status == "ok" and out.normalize_fixes == ["name_native"]


async def test_slow_call_becomes_job(env):
    async with env as h:
        out = await h.dispatcher.dispatch("tb__slow", {"seconds": 0.8}, call_context())
        assert out.status == "running" and out.job_id.startswith("j_")
        assert "Still running" in out.result.content[0]["text"]
        st = await h.dispatcher.job_status(out.job_id, principal())
        assert st.status == "running"
        await h.dispatcher.jobs.wait_all()
        st = await h.dispatcher.job_status(out.job_id, principal())
        assert st.status == "ok" and st.result.content[0]["text"] == "slept 0.8"


async def test_job_hard_timeout(env):
    async with env as h:
        out = await h.dispatcher.dispatch("tb__slow", {"seconds": 5}, call_context())
        assert out.status == "running"
        await h.dispatcher.jobs.wait_all()
        st = await h.dispatcher.job_status(out.job_id, principal())
        assert st.status == "timeout"


async def test_unknown_job_and_draft(env):
    async with env as h:
        assert (await h.dispatcher.job_status("j_nope", principal())).status == "error"
        assert (await h.dispatcher.draft_status("d_nope", principal())).status == "error"


async def test_big_result_is_capped(env):
    async with env as h:
        out = await h.dispatcher.dispatch("tb__big", {}, call_context())
        assert out.status == "ok" and out.result.structured["too_large"] is True
        assert h.services.calllog.records[-1].error_code == "too_large"


async def test_exception_in_tool_is_scrubbed(env, caplog):
    async with env as h:
        default_scrubber.add_secret(SECRET)
        out = await h.dispatcher.dispatch("tb__boom", {}, call_context())
        assert out.status == "error" and SECRET not in json.dumps(out.result.content)


async def test_quarantined_and_guest(env):
    async with env as h:
        h.catalog.entries["tb__echo"].status = "quarantined"
        h.catalog.get = lambda name: _get_any(h.catalog, name)
        out = await h.dispatcher.dispatch("tb__echo", {}, call_context())
        assert out.status == "quarantined" and h.prov.calls == []


async def _get_any(catalog, name):
    return catalog.entries.get(name)


async def test_builtin_tools_changed_resyncs(env):
    async with env as h:
        await h.prov.set_tools([tool_def("echo", effect="read"), tool_def("new_one")])
        assert "tb__new_one" in h.catalog.entries
        assert h.catalog.entries["tb__slow"].status == "gone"
        assert h.services.events.published[-1][0] == "catalog_changed"


# ---------------------------------------------------------------- secret bindings


async def test_secret_bound_to_another_upstream_is_denied(env):
    async with env as h:
        for ref in ("oth/token", "loose/token"):  # bound elsewhere / not bound at all
            out = await h.dispatcher.dispatch(
                "tb__echo", {"token": {"$secret": ref}}, call_context())
            assert out.status == "denied", ref
            assert out.result.structured["error"]["code"] == "secret_not_allowed"
        assert h.prov.calls == []  # the value never left the server
        out = await h.dispatcher.dispatch(  # named after the upstream: allowed
            "tb__echo", {"token": {"$secret": "tb/own"}}, call_context())
        assert out.status == "ok" and h.prov.calls[-1][1]["token"] == "own-value-1234567"


async def test_draft_with_unbound_secret_fails_at_execution(env):
    async with env as h:
        h.catalog.entries["tb__send_message"].secret_slots = ["/token"]
        out = await h.dispatcher.dispatch(
            "tb__send_message", {"token": {"$secret": "oth/token"}, "text": "t"},
            call_context())
        ob = h.services.outbox
        with pytest.raises(Exception, match="not bound"):
            await ob.approve(out.draft_id, Approval("cli", "o", ob.clock.now()))
        assert h.sent == []
        assert (await ob.get(out.draft_id)).status == "failed"


# ---------------------------------------------------------------- draft safety


async def _draft(h):
    out = await h.dispatcher.dispatch("tb__send_message", {"text": "x"}, call_context())
    assert out.status == "pending_confirmation"
    return out.draft_id, h.services.outbox


@pytest.mark.parametrize("change", ["quarantined", "changed"])
async def test_approved_draft_not_run_when_tool_held(env, change):
    async with env as h:
        did, ob = await _draft(h)
        h.catalog.entries["tb__send_message"].status = change
        h.catalog.get = lambda name: _get_any(h.catalog, name)  # even if get() returns it
        with pytest.raises(Exception, match="held for owner review"):
            await ob.approve(did, Approval("cli", "o", ob.clock.now()))
        assert h.sent == []
        d = await ob.get(did)
        assert d.status == "failed" and d.result["code"] == "tool_changed"


async def test_approved_draft_not_run_against_other_entry_with_same_name(env):
    async with env as h:
        did, ob = await _draft(h)
        h.catalog.entries["tb__send_message"].id += 1000  # name now held by another entry
        with pytest.raises(Exception, match="changed since the draft"):
            await ob.approve(did, Approval("cli", "o", ob.clock.now()))
        assert h.sent == []
        assert (await ob.get(did)).result["code"] == "tool_changed"


async def test_cancelled_approver_does_not_cancel_the_send(env):
    """The send belongs to the approval, not to the request that carried it: a closed tab
    (cancelled caller) leaves it running, and its real outcome is recorded."""
    async with env as h:
        did, ob = await _draft(h)
        gate = asyncio.Event()

        async def hang(args, ctx):
            await gate.wait()
            return ToolResult.text("delivered late")

        h.prov._handlers["send_message"] = hang
        task = asyncio.ensure_future(ob.approve(did, Approval("cli", "o", ob.clock.now())))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await ob.get(did)).status == "sending"
        gate.set()
        await asyncio.gather(*list(ob._sends))
        assert (await ob.get(did)).status == "sent"


async def test_shutdown_does_not_leave_a_send_in_sending(env):
    async with env as h:
        did, ob = await _draft(h)

        async def hang(args, ctx):
            await asyncio.Event().wait()
            return ToolResult.text("never")

        h.prov._handlers["send_message"] = hang
        task = asyncio.ensure_future(ob.approve(did, Approval("cli", "o", ob.clock.now())))
        await asyncio.sleep(0.05)
        await ob.close()
        with pytest.raises(asyncio.CancelledError):
            await task
        d = await ob.get(did)
        assert d.status == "failed" and d.result["code"] == "interrupted"
        st = await h.dispatcher.draft_status(did, principal())
        assert "UNKNOWN" in st.result.content[0]["text"]


async def test_stale_sending_reported_as_failed(env):
    from datetime import timedelta

    async with env as h:
        did, ob = await _draft(h)
        row = ob.store.rows[did]
        row.status = "sending"  # its process died mid-send
        row.decided_at = ob.clock.now() - timedelta(hours=1)
        d = await ob.get(did)
        assert d.status == "failed" and d.result["code"] == "interrupted"
        assert [x.id for x in await ob.list(None)] == [did]


@pytest.mark.parametrize("past_expiry_ms", [0, 1])
async def test_draft_approved_at_expiry_is_not_sent(env, past_expiry_ms):
    """``expires_at <= now`` is expired, including the exact instant.

    The clock is injected: sleeping a few ms and re-reading the wall clock is not a
    test of this (Windows' clock ticks every ~16 ms and ``asyncio.sleep(0.01)`` may
    return within the same tick, so "now" did not move and the draft was rightly sent)."""
    from datetime import timedelta

    from selfmcp_core.clock import FrozenClock

    async with env as h:
        did, ob = await _draft(h)
        ob.clock = clock = FrozenClock(ob.clock.now())
        ob.store.rows[did].expires_at = clock.now() + timedelta(milliseconds=1)
        clock.advance(timedelta(milliseconds=1 + past_expiry_ms))
        # The Python pre-check sees a stale row; the atomic UPDATE must still refuse.
        ob.store.get = _stale_get(ob.store, ob.store.rows[did])
        with pytest.raises(DraftExpired):
            await ob.approve(did, Approval("cli", "o", clock.now()))
        assert h.sent == []
        assert ob.store.rows[did].status == "expired"


async def test_draft_approved_just_before_expiry_is_sent(env):
    """The other side of the boundary, and proof the frozen clock is what decides."""
    from datetime import timedelta

    from selfmcp_core.clock import FrozenClock

    async with env as h:
        did, ob = await _draft(h)
        ob.clock = clock = FrozenClock(ob.clock.now())
        ob.store.rows[did].expires_at = clock.now() + timedelta(milliseconds=1)
        await ob.approve(did, Approval("cli", "o", clock.now()))
        assert len(h.sent) == 1 and ob.store.rows[did].status == "sent"


def _stale_get(store, row):
    from dataclasses import replace

    real = store.get
    calls = {"n": 0}

    async def get(draft_id):
        calls["n"] += 1
        if calls["n"] == 1:  # first read: as if read just before the expiry
            return replace(row, expires_at=row.expires_at.replace(year=2100))
        return await real(draft_id)

    return get


async def test_draft_status_hidden_from_other_connections(env):
    async with env as h:
        did, _ob = await _draft(h)
        from dataclasses import replace

        guest = replace(principal(), kind="guest")
        st = await h.dispatcher.draft_status(did, guest)
        assert st.status == "error" and st.result.structured["error"]["code"] == "unknown_draft"
        assert (await h.dispatcher.draft_status(did, principal())).status \
            == "pending_confirmation"


async def test_catalog_changed_published_once_per_sync(tmp_path, monkeypatch, support):
    """Integration (ADR 0016): with the real catalog store the store owns the event."""
    from selfmcp_server.catalog.memory import MemoryCatalogStore

    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    monkeypatch.setenv("SELFMCP_GATEWAY_WATCH_LIST_CHANGED", "false")
    settings = Settings(env="test", use_fakes=False, data_dir=tmp_path / "data",
                        log_json=False)
    prov = StaticToolProvider("tb", [tool_def("echo", effect="read")])
    holder: dict = {}
    catalog = MemoryCatalogStore(events=lambda: holder["h"].services.events)

    def builtin(ctx):
        ctx.add_builtin_provider(prov)

    h = support.Harness(settings, extra=[builtin], services={"catalog": catalog})
    holder["h"] = h
    async with h:
        published = [e for e in h.services.events.published if e[0] == "catalog_changed"]
        versions = [v for _, v in published]
        assert versions and len(versions) == len(set(versions))


async def test_revealed_value_skips_the_scrubber_only_for_builtins(env):
    async with env as h:
        default_scrubber.add_secret(SECRET)
        out = await h.dispatcher.dispatch("tb__shown", {}, call_context())
        kind = getattr(h.prov, "kind", None)
        if kind == "builtin":
            assert out.result.content[0]["text"] == SECRET
        else:
            assert SECRET not in out.result.content[0]["text"]
        assert SECRET not in str(out.result.structured)
