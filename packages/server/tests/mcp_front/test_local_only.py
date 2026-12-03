"""WS-C5 front wiring (ARCH §5.5, ADR 0031): local-only capabilities are routed, not faked.
``search_tools`` returns them with ``available_on``/``callable_here``; calling one through
the hub is refused with "available only on <device>" instead of "unknown tool"."""

from __future__ import annotations

from typing import Any

import pytest

from selfmcp_core.testing.device_fakes import FakeDeviceRegistry, device_view
from selfmcp_core.testing.fakes import guest, principal
from selfmcp_server.mcp_front.server import FrontServer

from .conftest import Stack

pytestmark = [pytest.mark.m2a, pytest.mark.devices]
PV = "2026-07-28"


class _Services:
    def __init__(self, base: Any, **extra: Any) -> None:
        self._base, self._extra = base, extra

    def __getattr__(self, name: str) -> Any:
        return self._extra[name] if name in self._extra else getattr(self._base, name)

    def require(self, name: str) -> Any:
        value = getattr(self, name)
        assert value is not None, name
        return value


def _setup(stack: Stack) -> tuple[FrontServer, Any, Any]:
    reg = FakeDeviceRegistry()
    work = device_view("work-laptop", facts={"local_mcps": ["browser-control"]})
    phone = device_view("phone", kind="account_surface", os=None)
    for d in (work, phone):
        reg.devices[d.id] = d
    svc = _Services(stack.app.state.ctx.services, devices=reg)
    return FrontServer(lambda: svc), work, phone


async def test_search_tools_lists_where_a_local_capability_lives(stack: Stack) -> None:
    f, work, phone = _setup(stack)
    r = await f.call(principal(device_id=phone.id), "search_tools",
                     {"query": "control the browser"}, protocol_version=PV)
    assert not r.is_error
    local = [t for t in r.structured["tools"] if t.get("local_only")]
    assert local == [{"name": "browser-control", "summary": "local-only capability of a device",
                      "local_only": True, "available_on": ["work-laptop"],
                      "callable_here": False, "pinned": False, "direct": False,
                      "needs_confirmation": False, "long_running": False}]
    assert "browser-control: only on work-laptop (not this device" in r.content[0]["text"]
    here = await f.call(principal(device_id=work.id), "search_tools",
                        {"query": "browser"}, protocol_version=PV)
    hit = next(t for t in here.structured["tools"] if t.get("local_only"))
    assert hit["callable_here"] is True and hit["available_on"] == ["work-laptop"]


@pytest.mark.parametrize("name", ["browser-control", "browser_control__navigate",
                                  "browser-control.click"])
async def test_call_through_hub_is_refused_with_the_device(stack: Stack, name: str) -> None:
    f, _work, phone = _setup(stack)
    for r in (await f.call(principal(device_id=phone.id), name, {}, protocol_version=PV),
              await f.call(principal(device_id=phone.id), "call_tool",
                           {"name": name, "arguments": {}}, protocol_version=PV)):
        assert r.is_error
        assert r.structured["error"] == "not_on_this_device"
        assert r.structured["available_on"] == ["work-laptop"]
        assert r.structured["callable_here"] is False
        assert "available only on work-laptop" in r.content[0]["text"]
    assert stack.dispatcher.calls == []  # never dispatched


async def test_on_its_own_device_the_refusal_says_use_the_client(stack: Stack) -> None:
    f, work, _ = _setup(stack)
    r = await f.call(principal(device_id=work.id), "call_tool",
                     {"name": "browser-control", "arguments": {}}, protocol_version=PV)
    assert r.is_error and r.structured["error"] == "local_only"
    assert r.structured["callable_here"] is True


async def test_unknown_names_and_guests_keep_unknown_tool(stack: Stack) -> None:
    f, _work, phone = _setup(stack)
    r = await f.call(principal(device_id=phone.id), "browserish", {}, protocol_version=PV)
    assert r.structured["error"] != "not_on_this_device"
    g = await f.call(guest(), "search_tools", {"query": "browser control"},
                     protocol_version=PV)
    assert not any(t.get("local_only") for t in (g.structured or {}).get("tools", []))
