"""ADR 0095: status, overview and search_tools agree about installed connector instances
the gateway does not serve (never started, cannot run here, waiting for setup)."""

from __future__ import annotations

from typing import Any

from selfmcp_core.contracts.dispatch import UpstreamHealth
from selfmcp_core.testing.fakes import principal

from .conftest import Stack
from .test_m1_fixes import PV, front

WHY = "installed, ready: Running MCP packages ... is turned off on this server"


class FakeConnectors:
    def __init__(self) -> None:
        self.seen: list[set[str]] = []

    async def connect(self, *a: Any, **kw: Any) -> Any:
        raise AssertionError("not used")

    async def instance_health(self, present: set[str]) -> list[UpstreamHealth]:
        self.seen.append(set(present))
        return [UpstreamHealth("u_hetzner", "hetzner", "connector", "down", last_error=WHY)]


async def test_status_overview_and_search_agree(stack: Stack) -> None:
    conn = FakeConnectors()
    f = front(stack, connectors=conn)
    me = principal()
    r = await f.call(me, "status", {"upstream": "hetzner"}, protocol_version=PV)
    text = r.content[0]["text"]
    assert "No service" not in text
    assert "- hetzner: down (0 tools) - " + WHY in text
    assert r.structured and r.structured["services"] == [
        {"service": "hetzner", "state": "down", "tools": 0, "last_error": WHY}]
    assert conn.seen and "u_hetzner" not in conn.seen[0]  # gateway ids passed as present

    r = await f.call(me, "status", {}, protocol_version=PV)
    services = {s["service"]: s for s in (r.structured or {})["services"]}
    assert services["hetzner"]["state"] == "down"

    r = await f.call(me, "overview", {}, protocol_version=PV)
    assert "- hetzner: down (" + WHY in r.content[0]["text"]
    health = {h["service"]: h for h in (r.structured or {})["health"]}
    assert health["hetzner"]["last_error"] == WHY

    r = await f.call(me, "search_tools", {"query": "list servers", "upstream": "hetzner"},
                     protocol_version=PV)
    hint = (r.structured or {}).get("hint", "")
    assert "service 'hetzner' is down" in hint and WHY in hint


async def test_status_unknown_service_still_says_so(stack: Stack) -> None:
    r = await front(stack, connectors=FakeConnectors()).call(
        principal(), "status", {"upstream": "nope"}, protocol_version=PV)
    assert "No service 'nope'." in r.content[0]["text"]
