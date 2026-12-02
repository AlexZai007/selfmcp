"""WS4 acceptance against Postgres + the remote fixture (PLAN M1: -m "m1 and gateway")."""

import asyncio
import json
import time
import uuid

import pytest
from sqlalchemy import text
from typer.testing import CliRunner

from selfmcp_core.testing.fakes import call_context
from selfmcp_server.gateway.upstream_remote import UpstreamError

pytestmark = [pytest.mark.m1, pytest.mark.gateway, pytest.mark.integration]

TOKEN = "hdr-" + uuid.uuid4().hex
ECHOED = "echo-" + uuid.uuid4().hex


@pytest.fixture
def harness(db_settings, monkeypatch, support):
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    support.write_dev_env(db_settings.data_dir, {"fx/auth": f"Bearer {TOKEN}",
                                                 "fx/value": ECHOED})

    def catalog(ctx):
        ctx.provide("catalog", support.PgTestCatalog(lambda: ctx.engine))

    def make():
        _bind(monkeypatch)
        return support.Harness(db_settings, extra=[catalog])

    return make


async def _add(h, url, support, ns):
    return await h.registry.add_remote(
        ns, url, {"Authorization": "fx/auth"}, effects={"read": support.READ_TOOLS},
        secret_slots={"whoami": ["/value"], "fail": ["/message"]})


_USED: list[str] = []


def _ns() -> str:
    ns = "g" + uuid.uuid4().hex[:7]
    _USED.append(ns)
    return ns


def _bind(monkeypatch) -> None:
    """Secret refs are deny by default (ADR 0014): bind the fx/* refs to every test ns."""
    ups = [f"u_{n}" for n in _USED]
    monkeypatch.setenv("SELFMCP_GATEWAY_SECRET_BINDINGS",
                       json.dumps({"fx/auth": ups, "fx/value": ups}))


async def test_remote_tools_in_catalog_callable_and_event(harness, remote_fixture_url, support):
    ns = _ns()
    async with harness() as h:
        await _add(h, remote_fixture_url, support, ns)
        names = {e.exposed_name for e in await h.services.catalog.active()}
        assert {f"{ns}__echo", f"{ns}__send_message", f"{ns}__slow"} <= names
        assert any(t == "catalog_changed" for t, _ in h.services.events.published)
        for via in ("call_tool", "direct", "direct_unlisted"):
            out = await h.dispatcher.dispatch(f"{ns}__echo", {"text": via},
                                              call_context(via=via))
            assert out.status == "ok" and out.result.content[0]["text"] == via


async def test_slow_40_returns_job_within_26s(harness, remote_fixture_url, support):
    ns = _ns()
    async with harness() as h:
        await _add(h, remote_fixture_url, support, ns)
        t = time.monotonic()
        out = await h.dispatcher.dispatch(f"{ns}__slow", {"seconds": 40}, call_context())
        assert out.status == "running" and out.job_id
        assert time.monotonic() - t < 26
        p = call_context().principal
        assert (await h.dispatcher.job_status(out.job_id, p)).status == "running"
        await h.dispatcher.jobs.wait_all()
        st = await h.dispatcher.job_status(out.job_id, p)
        assert st.status == "ok" and "slept 40" in st.result.content[0]["text"]


async def test_send_message_waits_for_cli_approval(harness, remote_fixture_url, support,
                                                   db_settings, monkeypatch):
    fx = support.remote_fixture()
    ns, marker = _ns(), uuid.uuid4().hex
    async with harness() as h:
        await _add(h, remote_fixture_url, support, ns)
        out = await h.dispatcher.dispatch(f"{ns}__send_message",
                                          {"to": "someone", "text": marker}, call_context())
        assert out.status == "pending_confirmation" and out.draft_id
        await asyncio.sleep(0.5)
        assert not any(m["text"] == marker for m in fx.SENT)  # not executed

        import selfmcp_server.app as app_mod
        from selfmcp_server.cli import build_cli

        def catalog(ctx):
            ctx.provide("catalog", support.PgTestCatalog(lambda: ctx.engine))

        monkeypatch.setattr(app_mod, "DEFAULT_MODULES", (catalog, *support.MY_MODULES))
        cli = build_cli(db_settings)
        r = await asyncio.to_thread(CliRunner().invoke, cli, ["outbox", "approve",
                                                               out.draft_id])
        assert r.exit_code == 0, r.output
        assert "sent" in r.output
        assert sum(m["text"] == marker for m in fx.SENT) == 1
        r = await asyncio.to_thread(CliRunner().invoke, cli, ["outbox", "approve",
                                                               out.draft_id])
        assert r.exit_code == 1 and "draft_not_pending" in r.output  # never twice
        assert sum(m["text"] == marker for m in fx.SENT) == 1
        st = await h.dispatcher.draft_status(out.draft_id, call_context().principal)
        assert st.status == "ok" and marker in json.dumps(st.result.structured)


async def test_secret_outside_slot_not_allowed(harness, remote_fixture_url, support):
    ns = _ns()
    async with harness() as h:
        await _add(h, remote_fixture_url, support, ns)
        out = await h.dispatcher.dispatch(f"{ns}__echo", {"text": {"$secret": "fx/value"}},
                                          call_context())
        assert out.status == "denied"
        assert out.result.structured["error"]["code"] == "secret_not_allowed"


async def test_echoed_secrets_scrubbed_everywhere(harness, remote_fixture_url, support,
                                                  caplog):
    ns, bad = _ns(), _ns()
    async with harness() as h:
        await _add(h, remote_fixture_url, support, ns)
        out = await h.dispatcher.dispatch(
            f"{ns}__whoami", {"value": {"$secret": "fx/value"}}, call_context())
        text_out = json.dumps([out.result.content, out.result.structured])
        assert out.status == "ok" and TOKEN not in text_out and ECHOED not in text_out
        out = await h.dispatcher.dispatch(
            f"{ns}__fail", {"message": {"$secret": "fx/value"}}, call_context())
        assert out.status == "error" and ECHOED not in json.dumps(out.result.content)
        # last_error: an upstream whose errors echo the Authorization header.
        broken = remote_fixture_url.rsplit("/", 1)[0] + "/broken"
        with pytest.raises(UpstreamError):
            await h.registry.add_remote(bad, broken, {"Authorization": "fx/auth"})
        await h.services.calllog.flush()
        async with h.ctx.engine.connect() as conn:
            row = (await conn.execute(text(
                "SELECT state, last_error_scrubbed FROM upstream WHERE ns = :ns"),
                {"ns": bad})).one()
            assert row.state == "error" and row.last_error_scrubbed
            assert TOKEN not in row.last_error_scrubbed
            assert "rejected credentials" in row.last_error_scrubbed
            assert "[redacted]" in row.last_error_scrubbed
            for table in ("upstream", "tool_call", "job", "outbox"):
                dump = (await conn.execute(text(f"SELECT string_agg(t::text, ' ') FROM "
                                                f"{table} t"))).scalar_one() or ""
                assert ECHOED not in dump and TOKEN not in dump, table
        from selfmcp_core.logging import ScrubbingJsonFormatter

        fmt = ScrubbingJsonFormatter()
        logs = "\n".join(fmt.format(r) for r in caplog.records)
        assert ECHOED not in logs and TOKEN not in logs


async def test_upstream_cli_add_list_sync(harness, remote_fixture_url, support, db_settings,
                                          monkeypatch):
    import selfmcp_server.app as app_mod
    from selfmcp_server.cli import build_cli

    def catalog(ctx):
        ctx.provide("catalog", support.PgTestCatalog(lambda: ctx.engine))

    monkeypatch.setattr(app_mod, "DEFAULT_MODULES", (catalog, *support.MY_MODULES))
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "postgres")
    ns = _ns()
    _bind(monkeypatch)
    cli = build_cli(db_settings)
    run = CliRunner().invoke
    r = await asyncio.to_thread(run, cli, [
        "upstream", "add-remote", "--ns", ns, "--url", remote_fixture_url,
        "--header", "Authorization=secret:fx/auth", "--read", "echo", "--read", "add",
        "--secret-slot", "whoami:/value"])
    assert r.exit_code == 0 and f"u_{ns}:" in r.output and "added" in r.output, r.output
    r = await asyncio.to_thread(run, cli, ["upstream", "add-remote", "--ns", "x", "--url",
                                           remote_fixture_url, "--header", "A=plain"])
    assert r.exit_code != 0
    r = await asyncio.to_thread(run, cli, ["upstream", "list"])
    assert r.exit_code == 0 and ns in r.output and TOKEN not in r.output
    r = await asyncio.to_thread(run, cli, ["upstream", "sync", ns])
    assert r.exit_code == 0 and "+0" in r.output, r.output
    async with harness() as h:
        e = await h.services.catalog.get(f"{ns}__echo")
        assert e.effect == "read"
        assert (await h.services.catalog.get(f"{ns}__whoami")).secret_slots == ["/value"]
        assert (await h.services.catalog.get(f"{ns}__slow")).effect == "send"
