"""IMP-9: a token used from a network not seen before raises an owner alert."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_core.testing.fakes import FakeInbox
from selfmcp_server.modules.approvals.network import (
    MemoryNetworkStore,
    NetworkAwareVerifier,
    NetworkWatch,
    network_of,
)

pytestmark = [pytest.mark.m3, pytest.mark.approvals]
HOME, HOME_2, AWAY = "192.0.2.10", "192.0.2.200", "198.51.100.7"  # RFC 5737 test nets


def test_network_of_keeps_only_a_prefix() -> None:
    assert network_of(HOME) == "192.0.2.0/24" == network_of(HOME_2)
    assert network_of("2001:db8:12:3456::9") == "2001:db8:12::/48"
    assert network_of("::ffff:192.0.2.10") == "192.0.2.0/24"
    for junk in (None, "", "testclient", "unknown", "127.0.0.1", "::1", "0.0.0.0"):
        assert network_of(junk) is None


async def test_baseline_then_alert_once() -> None:
    clock = FrozenClock()
    inbox = FakeInbox(clock=clock)
    told: list[Any] = []

    async def notify(alert: Any, label: str) -> None:
        told.append((alert.network, label))

    watch = NetworkWatch(MemoryNetworkStore(), clock=clock, inbox=lambda: inbox, notify=notify)
    conn, other = uuid.uuid4(), uuid.uuid4()
    assert await watch.observe(conn, HOME, label="Laptop") is None  # baseline
    assert await watch.observe(conn, HOME_2) is None  # same /24
    assert await watch.observe(conn, "testclient") is None
    alert = await watch.observe(conn, AWAY, label="Laptop")
    assert alert is not None and alert.network == "198.51.100.0/24"
    assert told == [("198.51.100.0/24", "Laptop")]
    clock.advance(timedelta(hours=1))
    assert await watch.observe(conn, AWAY) is None  # known now: one alert per network
    assert await watch.observe(other, AWAY) is None  # baselines are per connection
    items = await inbox.list()
    assert [(i.topic, i.kind, i.connection_id) for i in items] == [
        ("auth.new_network", "notice", conn)]
    assert items[0].body == {"network": "198.51.100.0/24", "connection": "Laptop"}
    assert HOME not in repr(items[0].body) and AWAY not in repr(items[0].body)
    assert [a.network for a in await watch.alerts()] == ["198.51.100.0/24"]
    assert await watch.acknowledge(conn, "198.51.100.0/24")
    assert not await watch.acknowledge(conn, "198.51.100.0/24")
    assert await watch.alerts() == [] and len(await watch.alerts(pending_only=False)) == 1


async def test_alerts_continue_past_the_row_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from selfmcp_server.modules.approvals import network as mod

    monkeypatch.setattr(mod, "MAX_NETWORKS_PER_CONNECTION", 3)
    clock = FrozenClock()
    inbox = FakeInbox(clock=clock)
    store = MemoryNetworkStore()
    watch = NetworkWatch(store, clock=clock, inbox=lambda: inbox)
    conn = uuid.uuid4()
    for n in range(3):  # baseline + two alerts fill the table
        await watch.observe(conn, f"198.18.{n}.7")
    assert await store.count(conn) == 3
    alert = await watch.observe(conn, "203.0.113.7")  # past the cap: still an alert
    assert alert is not None and alert.network == "203.0.113.0/24"
    assert await store.count(conn) == 3  # ... and no new row
    assert await watch.observe(conn, "198.18.5.5") is None  # at most one per hour
    fresh = NetworkWatch(store, clock=clock, inbox=lambda: inbox)  # after a restart
    assert await fresh.observe(conn, "198.18.1.9") is None  # a recorded network: known
    clock.advance(timedelta(hours=1, minutes=1))
    assert await watch.observe(conn, "198.18.5.5") is not None
    bodies = [i.body for i in await inbox.list()]
    assert sum(1 for b in bodies if b.get("too_many_networks")) == 2

    async def broken(alert: Any, label: str) -> None:
        raise RuntimeError("sink down")

    loud = NetworkWatch(MemoryNetworkStore(), clock=clock, notify=broken)
    await loud.observe(conn, HOME)
    assert await loud.observe(conn, AWAY) is not None  # a failing sink loses no alert


async def test_verifier_wrapper_reports_and_never_breaks_auth() -> None:
    from types import SimpleNamespace

    conn = uuid.uuid4()
    at = SimpleNamespace(claims={"principal": SimpleNamespace(connection_id=conn,
                                                              client_label="CLI")})

    class Inner:
        service = "svc"

        async def verify_token(self, token: str) -> Any:
            return at if token == "good" else None

    ip = [HOME]
    watch = NetworkWatch(MemoryNetworkStore(), clock=FrozenClock())
    v = NetworkAwareVerifier(Inner(), watch, lambda: ip[0])
    assert v.service == "svc"
    assert await v.verify_token("bad") is None and await watch.store.count(conn) == 0
    assert await v.verify_token("good") is at
    ip[0] = AWAY
    assert await v.verify_token("good") is at
    assert [a.connection_id for a in await watch.alerts()] == [conn]

    async def boom(*a: Any, **k: Any) -> None:
        raise RuntimeError("db down")

    watch.observe = boom  # type: ignore[method-assign]
    assert await v.verify_token("good") is at


def test_real_token_from_a_new_network(make_harness: Any) -> None:
    """End to end over the app: bearer token, client address from the trusted proxy."""
    from starlette.responses import PlainTextResponse

    from selfmcp_server.auth import principal_from_token, protect

    async def echo(scope: Any, receive: Any, send: Any) -> None:
        p = principal_from_token()
        await PlainTextResponse(str(p.connection_id) if p else "-")(scope, receive, send)

    hh = make_harness(peer=("127.0.0.1", 50000))
    # the harness registers approvals last, so mount on the built app directly
    hh.client.app.mount("/mcp", protect(echo, hh.ctx.services.token_verifier))
    token = hh.call(hh.auth.create_static_token, label="Laptop").token

    def use(ip: str) -> str:
        r = hh.client.get("/mcp/", headers={"Authorization": f"Bearer {token}",
                                            "X-Forwarded-For": ip})
        assert r.status_code == 200, r.text
        return r.text

    conn = uuid.UUID(use(HOME))
    assert hh.call(hh.mod.watch.alerts) == []
    use(AWAY)
    alerts = hh.call(hh.mod.watch.alerts)
    assert [(a.connection_id, a.network) for a in alerts] == [(conn, "198.51.100.0/24")]
    use(AWAY)
    assert len(hh.call(hh.mod.watch.alerts)) == 1
