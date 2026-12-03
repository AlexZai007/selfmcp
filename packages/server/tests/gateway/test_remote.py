"""Gateway against the real remote fixture (Streamable HTTP on 127.0.0.1), in-memory stores."""

import asyncio
import json
import sys

import httpx2
import pytest
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS

from selfmcp_core.contracts import Approval
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import FakeCatalogStore, call_context
from selfmcp_server.gateway.upstream_remote import (
    RemoteUpstream,
    UpstreamError,
    UpstreamUnavailable,
)

TOKEN = "Bearer hdr-Kx72-unique-header-secret"


@pytest.fixture
def env(tmp_path, monkeypatch, support):
    for k in ("GATEWAY", "OUTBOX", "CALLLOG"):
        monkeypatch.setenv(f"SELFMCP_{k}_STORE", "memory")
    monkeypatch.setenv("SELFMCP_GATEWAY_SOFT_DEADLINE_S", "0.5")
    monkeypatch.setenv("SELFMCP_GATEWAY_MAX_RESULT_BYTES", "5000")
    # fx/auth is named after fx; the legacy upstream lg gets it by an explicit binding.
    monkeypatch.setenv("SELFMCP_GATEWAY_SECRET_BINDINGS", '{"fx/auth": ["u_lg"]}')
    data = tmp_path / "data"
    support.write_dev_env(data, {"fx/auth": TOKEN})
    settings = Settings(env="test", use_fakes=False, data_dir=data, log_json=False)
    return support.Harness(settings, services={"catalog": FakeCatalogStore()})


async def _add(h, url, support, ns="fx"):
    return await h.registry.add_remote(ns, url, {"Authorization": "fx/auth"},
                                       effects={"read": support.READ_TOOLS})


async def test_remote_tools_in_catalog_and_callable(env, remote_fixture_url, support):
    async with env as h:
        uid = await _add(h, remote_fixture_url, support)
        cat = h.services.catalog
        assert uid == "u_fx"
        assert cat.entries["fx__echo"].effect == "read"
        assert cat.entries["fx__send_message"].effect == "send"  # not declared -> send
        assert ("catalog_changed", 1) in h.services.events.published
        out = await h.dispatcher.dispatch("fx__add", {"a": 2, "b": 40}, call_context())
        assert out.status == "ok" and out.result.structured == {"result": 42}
        out = await h.dispatcher.dispatch("fx__fail", {"message": "nope"}, call_context())
        assert out.status == "error" and out.result.is_error
        health = {x.namespace: x for x in await h.registry.health()}
        assert health["fx"].state == "ok" and health["fx"].tools >= 8


async def test_header_secret_is_sent_but_scrubbed_from_result(env, remote_fixture_url, support):
    async with env as h:
        await _add(h, remote_fixture_url, support)
        out = await h.dispatcher.dispatch("fx__whoami", {"value": "v"}, call_context())
        text = json.dumps([out.result.content, out.result.structured])
        assert out.status == "ok" and "auth=" in text
        assert "hdr-Kx72" not in text and "[redacted]" in text


async def test_send_message_drafted_then_approved(env, remote_fixture_url, support):
    async with env as h:
        await _add(h, remote_fixture_url, support)
        out = await h.dispatcher.dispatch("fx__send_message", {"to": "bob", "text": "hi"},
                                          call_context())
        assert out.status == "pending_confirmation"
        ob = h.services.outbox
        await ob.approve(out.draft_id, Approval("cli", "o", ob.clock.now()))
        d = await ob.get(out.draft_id)
        assert d.status == "sent" and "sent to bob: hi" in json.dumps(d.result)


async def test_slow_becomes_job(env, remote_fixture_url, support):
    async with env as h:
        await _add(h, remote_fixture_url, support)
        out = await h.dispatcher.dispatch("fx__slow", {"seconds": 1.5}, call_context())
        assert out.status == "running"
        await h.dispatcher.jobs.wait_all()
        st = await h.dispatcher.job_status(out.job_id, call_context().principal)
        assert st.status == "ok" and "slept 1.5s" in st.result.content[0]["text"]


async def test_big_result_capped(env, remote_fixture_url, support):
    async with env as h:
        await _add(h, remote_fixture_url, support)
        out = await h.dispatcher.dispatch("fx__big_result", {"kb": 20}, call_context())
        assert out.result.structured["too_large"] is True


async def test_list_changed_resyncs_catalog(env, remote_fixture_url, support):
    async with env as h:
        await _add(h, remote_fixture_url, support)
        cat = h.services.catalog
        had_extra = "fx__extra" in cat.entries and cat.entries["fx__extra"].status == "active"
        await asyncio.sleep(0.3)  # the watcher is listening
        out = await h.dispatcher.dispatch("fx__toggle_extra", {}, call_context())
        assert out.status == "ok"
        for _ in range(100):
            e = cat.entries.get("fx__extra")
            if (e is not None and e.status == "active") != had_extra:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("list_changed did not re-sync the catalog")
        await h.dispatcher.dispatch("fx__toggle_extra", {}, call_context())  # restore


async def test_modern_server_uses_modern_era(env, remote_fixture_url, support):
    async with env as h:
        uid = await _add(h, remote_fixture_url, support)
        await h.dispatcher.dispatch("fx__echo", {"text": "x"}, call_context())
        assert h.registry.provider(uid).protocol_version in MODERN_PROTOCOL_VERSIONS


async def test_legacy_server_list_and_call(env, legacy_fixture_url, support):
    async with env as h:
        uid = await _add(h, legacy_fixture_url, support, ns="lg")
        assert h.services.catalog.entries["lg__echo"].effect == "read"
        out = await h.dispatcher.dispatch("lg__add", {"a": 1, "b": 2}, call_context())
        assert out.status == "ok" and out.result.structured == {"result": 3}
        assert h.registry.provider(uid).protocol_version in HANDSHAKE_PROTOCOL_VERSIONS
        out = await h.dispatcher.dispatch("lg__whoami", {}, call_context())
        assert out.status == "ok" and "hdr-Kx72" not in json.dumps(out.result.content)


async def test_legacy_list_changed_resyncs_catalog(env, legacy_fixture_url, support, caplog):
    caplog.set_level("INFO", logger="selfmcp_server.gateway.upstream_remote")
    async with env as h:
        await _add(h, legacy_fixture_url, support, ns="lg")
        cat = h.services.catalog
        had_extra = "lg__extra" in cat.entries and cat.entries["lg__extra"].status == "active"
        await asyncio.sleep(0.3)  # the watcher finished its initialize handshake
        out = await h.dispatcher.dispatch("lg__toggle_extra", {}, call_context())
        assert out.status == "ok"
        for _ in range(100):
            e = cat.entries.get("lg__extra")
            if (e is not None and e.status == "active") != had_extra:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("legacy list_changed notification did not re-sync the catalog")
        # The re-sync came from the session notification, not from a reconnect + resync.
        assert not [r for r in caplog.records if "watch dropped" in r.getMessage()]
        await h.dispatcher.dispatch("lg__toggle_extra", {}, call_context())  # restore


async def test_locked_vault_for_header_secret_is_not_an_upstream_failure(
        env, remote_fixture_url, support):
    async with env as h:
        uid = await _add(h, remote_fixture_url, support)
        remote = h.registry.provider(uid)
        remote.invalidate_headers()
        h.services.secrets.locked = True
        for _ in range(remote.breaker.threshold + 1):
            out = await h.dispatcher.dispatch("fx__echo", {"text": "x"}, call_context())
            assert out.status == "vault_locked"
            assert out.result.structured["error"]["code"] == "vault_locked"
        assert remote.breaker.state == "closed" and remote.breaker.consecutive == 0


async def test_header_secret_bound_elsewhere_is_denied(env, remote_fixture_url, support):
    async with env as h:
        await h.registry.add_remote("ot", remote_fixture_url, {"Authorization": "fx/auth"},
                                    effects={"read": support.READ_TOOLS}, sync=False)
        h.services.catalog.add_entry("ot", support_tool(), upstream_id="u_ot")
        out = await h.dispatcher.dispatch("ot__ping", {}, call_context())
        assert out.status == "denied"
        assert out.result.structured["error"]["code"] == "secret_not_allowed"


class _Refused(httpx2.AsyncBaseTransport):
    """Connection refused, at once. A real closed port is not a fixed-time failure:
    Windows retries the SYN and reports the refusal after ~2 s, past the soft deadline
    of this harness (0.5 s), so the call turned into a job instead of an error."""

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("All connection attempts failed", request=request)


@pytest.fixture
def refused(monkeypatch):
    real = RemoteUpstream.__init__

    def init(self, rec, **kw):
        kw.setdefault("transport", _Refused)
        real(self, rec, **kw)

    monkeypatch.setattr(RemoteUpstream, "__init__", init)


async def test_unreachable_upstream_breaker(env, support, refused):
    await _breaker_opens(env)


@pytest.mark.skipif(sys.platform == "win32",
                    reason="a refused local connect takes ~2 s on Windows (ADR 0043); "
                           "the injected-transport variant above runs there")
async def test_unreachable_upstream_breaker_real_port(env, support):
    """The real socket path: OSError from a closed port, wrapped by the SDK's task group."""
    await _breaker_opens(env)


async def _breaker_opens(env):
    async with env as h:
        url = "http://127.0.0.1:9/mcp"  # discard port: refused (or never dialled)
        with pytest.raises(UpstreamError):
            await h.registry.add_remote("dead", url, {})
        h.services.catalog.add_entry("dead", support_tool(), upstream_id="u_dead")
        for _ in range(4):
            out = await h.dispatcher.dispatch("dead__ping", {}, call_context())
            assert out.status == "error"
        out = await h.dispatcher.dispatch("dead__ping", {}, call_context())
        assert out.result.structured["error"]["code"] == "upstream_unavailable"
        remote = h.registry.provider("u_dead")
        with pytest.raises(UpstreamUnavailable):
            await remote.list_tools()
        health = {x.namespace: x for x in await h.registry.health()}
        assert health["dead"].state == "down" and health["dead"].last_error


def support_tool():
    from selfmcp_core.testing.fakes import tool_def

    return tool_def("ping", effect="read")
