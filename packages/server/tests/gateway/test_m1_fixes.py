# ruff: noqa: F811  (pytest fixture "env" imported from test_dispatch)
"""WS-C6 fixes in the dispatcher: F1 (hints never name hidden tools), F2 (``vault:use``),
F3 (one web worker; jobs interrupted by a restart), F8 (call-log identity columns)."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import timedelta

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.testing.fakes import call_context, guest, principal
from selfmcp_server.auth.scopes import preset_scopes
from selfmcp_server.gateway.dispatch import (
    GatewayDispatcher,
    ProcessModelError,
    check_process_model,
    has_vault_use,
)
from selfmcp_server.gateway.jobs import JobManager
from selfmcp_server.gateway.store import JobRecord

from .test_dispatch import env  # noqa: F401  (shared fixture)

pytestmark = pytest.mark.m2a


class SpyResolver:
    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.calls: list[str] = []
        self.locked = False

    async def resolve(self, ref: str, *, upstream_id: str, slot: str) -> str:
        self.calls.append(ref)
        return await self.inner.resolve(ref, upstream_id=upstream_id, slot=slot)  # type: ignore[attr-defined]


# ------------------------------------------------------------------ F2

@pytest.mark.parametrize("scopes", [preset_scopes("read-only"),
                                    frozenset({"tools", "tools:read", "notes:read"})])
async def test_secret_ref_needs_vault_use(env, scopes) -> None:
    async with env as h:
        spy = SpyResolver(h.services.secrets)
        h.services.secrets = spy
        p = principal(scopes=scopes)
        out = await h.dispatcher.dispatch("tb__echo", {"token": {"$secret": "svc/token"}},
                                          call_context(p))
        assert out.status == "denied"
        err = out.result.structured["error"]
        assert err["code"] == "insufficient_scope" and err["missing_scope"] == "vault:use"
        assert spy.calls == [] and h.prov.calls == []
        rec = h.services.calllog.records[-1]
        assert rec.status == "denied" and rec.error_code == "insufficient_scope"
        # the same call without a ref still runs for a read-capable token
        out = await h.dispatcher.dispatch("tb__echo", {"text": "plain"}, call_context(p))
        assert out.status == "ok"


async def test_secret_ref_with_vault_use_resolves(env) -> None:
    async with env as h:
        spy = SpyResolver(h.services.secrets)
        h.services.secrets = spy
        p = principal(scopes=frozenset({"tools", "tools:read", "vault:use"}))
        out = await h.dispatcher.dispatch("tb__echo", {"token": {"$secret": "svc/token"}},
                                          call_context(p))
        assert out.status == "ok" and spy.calls == ["svc/token"]


def test_has_vault_use() -> None:
    assert has_vault_use(principal())  # "mcp" = everything
    assert has_vault_use(principal(scopes=frozenset({"vault:use"})))
    assert not has_vault_use(principal(scopes=preset_scopes("read-only")))
    assert not has_vault_use(guest(scopes=frozenset({"mcp", "vault:use"})))


# ------------------------------------------------------------------ F1

async def test_unknown_name_hint_skips_hidden_tools(env) -> None:
    async with env as h:
        ro = principal(scopes=preset_scopes("read-only"))
        out = await h.dispatcher.dispatch("tb__send_mesage", {}, call_context(ro))
        assert out.status in ("hallucinated", "denied")
        assert "tb__send_message" not in str(out.result.content)
        assert h.sent == [] and h.prov.calls == []


async def test_dispatcher_gate_applies_upstream_allow_list(env) -> None:
    async with env as h:
        base = principal()
        other = dataclasses.replace(base, upstream_allow=frozenset({"notes"}))
        out = await h.dispatcher.dispatch("tb__echo", {"text": "x"}, call_context(other))
        assert out.status == "denied"
        assert out.result.structured["error"]["code"] == "insufficient_scope"
        assert h.prov.calls == []
        mine = dataclasses.replace(base, upstream_allow=frozenset({"tb"}))
        assert (await h.dispatcher.dispatch("tb__echo", {"text": "x"},
                                            call_context(mine))).status == "ok"


async def test_dispatcher_gate_refuses_reserved_tools(env) -> None:
    async with env as h:
        entry = h.catalog.entries["tb__echo"]
        h.catalog.entries["tb____setup"] = dataclasses.replace(
            entry, id=entry.id + 5000, name="__setup", exposed_name="tb____setup")
        out = await h.dispatcher.dispatch("tb____setup", {}, call_context())
        assert out.status == "denied"
        assert out.result.structured["error"]["code"] == "insufficient_scope"
        assert h.prov.calls == []


# ------------------------------------------------------------------ F3

@pytest.mark.parametrize(("environ", "workers"), [
    ({}, 1), ({"SELFMCP_WEB_WORKERS": "1"}, 1),
    ({"SELFMCP_WEB_WORKERS": "3", "SELFMCP_STICKY_SESSIONS": "1"}, 3)])
def test_process_guard_allows(environ, workers) -> None:
    assert check_process_model(environ) == workers


@pytest.mark.parametrize("environ", [
    {"SELFMCP_WEB_WORKERS": "2"}, {"SELFMCP_WEB_WORKERS": "2", "SELFMCP_STICKY_SESSIONS": "0"},
    {"SELFMCP_WEB_WORKERS": "0"}, {"SELFMCP_WEB_WORKERS": "many"}])
def test_process_guard_refuses(environ) -> None:
    with pytest.raises(ProcessModelError):
        check_process_model(environ)


async def test_dispatcher_refuses_to_start_with_two_workers(env, monkeypatch) -> None:
    async with env as h:
        d = h.dispatcher
        monkeypatch.setenv("SELFMCP_WEB_WORKERS", "2")
        monkeypatch.delenv("SELFMCP_STICKY_SESSIONS", raising=False)
        with pytest.raises(ProcessModelError):
            GatewayDispatcher(d.deps, d.registry, d.jobs, hasher=d._hasher)


async def test_restart_marks_running_job_interrupted(env) -> None:
    async with env as h:
        d = h.dispatcher
        now = d.clock.now()
        # a job left "running" by the previous process (its task died with it)
        await d.jobs.store.create_job(JobRecord(
            id="j_before_restart", call_id="c_old", exposed_name="tb__slow",
            connection_id=principal().connection_id, status="running",
            created_at=now - timedelta(seconds=5), expires_at=now + timedelta(hours=24)))
        restarted = GatewayDispatcher(d.deps, d.registry, d.jobs, hasher=d._hasher,
                                      clock=FrozenClock(now + timedelta(seconds=1)))
        st = await restarted.job_status("j_before_restart", principal())
        assert st.result.is_error and st.result.structured["status"] == "interrupted"
        assert "INTERRUPTED" in st.result.content[0]["text"]
        assert (await d.jobs.store.get_job("j_before_restart")).status == "interrupted"
        again = await restarted.job_status("j_before_restart", principal())
        assert again.result.structured["status"] == "interrupted"


async def test_graceful_shutdown_reads_as_interrupted(env) -> None:
    async with env as h:
        d = h.dispatcher
        out = await d.dispatch("tb__slow", {"seconds": 1.5}, call_context())
        assert out.status == "running"
        await asyncio.sleep(0.05)  # the job waiter is running, as on a real server
        await d.jobs.shutdown()  # graceful restart: the task is cancelled, row stored
        assert (await d.jobs.store.get_job(out.job_id)).status == "interrupted"
        fresh = JobManager(d.jobs.store, clock=d.jobs.clock)
        restarted = GatewayDispatcher(d.deps, d.registry, fresh, hasher=d._hasher)
        st = await restarted.job_status(out.job_id, principal())
        assert st.result.is_error and st.result.structured["status"] == "interrupted"


async def test_own_running_job_is_not_interrupted(env) -> None:
    async with env as h:
        out = await h.dispatcher.dispatch("tb__slow", {"seconds": 0.8}, call_context())
        assert out.status == "running"
        assert (await h.dispatcher.job_status(out.job_id, principal())).status == "running"
        await h.dispatcher.jobs.wait_all()
        assert (await h.dispatcher.job_status(out.job_id, principal())).status == "ok"


# ------------------------------------------------------------------ F8

async def test_call_record_has_principal_id_and_verification(env) -> None:
    async with env as h:
        p = principal(client_verified=True)
        await h.dispatcher.dispatch("tb__echo", {"text": "x"}, call_context(p))
        rec = h.services.calllog.records[-1]
        assert rec.principal_id == "owner" and rec.client_verified is True
        g = guest(scopes=frozenset({"mcp"}))
        await h.dispatcher.dispatch("tb__echo", {"text": "x"}, call_context(g))
        rec = h.services.calllog.records[-1]
        assert rec.principal_id == g.principal_id and rec.principal_id.startswith("guest:")
        assert rec.client_verified is False and rec.status == "denied"
