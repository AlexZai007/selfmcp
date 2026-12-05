"""ADR 0099: an MCP the owner switched off for a device or client is invisible and
uncallable there; "read" and "nosend" hide the tools that change or send."""

from __future__ import annotations

import uuid
from pathlib import Path

from selfmcp_core.contracts.scopes import upstream_mode
from selfmcp_core.testing.fakes import principal
from selfmcp_server.modules.permissions.access import AccessRules, client_key, device_key

from .conftest import Stack
from .test_m1_fixes import PV, front


def _names(tools: list[dict[str, object]]) -> set[str]:
    return {str(t["name"]) for t in tools}


async def test_switched_off_mcp_is_invisible_and_uncallable(stack: Stack) -> None:
    f = front(stack)
    phone = principal(mode="full", upstream_modes=(("u_tg", "off"),))
    laptop = principal(mode="full")
    assert "tg__send_message" in _names(await f.list_tools(laptop))
    listed = _names(await f.list_tools(phone))
    assert not any(n.startswith("tg__") for n in listed) and "notes_search" in listed
    before = len(stack.dispatcher.calls)
    r = await f.call(phone, "tg__send_message", {"chat": "x", "text": "hi"},
                     protocol_version=PV)
    assert r.is_error and len(stack.dispatcher.calls) == before  # never dispatched
    r = await f.call(phone, "search_tools", {"query": "telegram send message"},
                     protocol_version=PV)
    assert not any(t["name"].startswith("tg__")
                   for t in (r.structured or {}).get("tools", []))
    r = await f.call(phone, "get_tool", {"name": "tg__send_message"}, protocol_version=PV)
    assert r.is_error
    r = await f.call(phone, "call_tool", {"name": "tg__send_message", "arguments": {}},
                     protocol_version=PV)
    assert r.is_error and len(stack.dispatcher.calls) == before


async def test_read_only_and_no_send_modes(stack: Stack) -> None:
    f = front(stack)
    every = _names(await f.list_tools(principal(mode="full")))
    assert {"media__veo_create", "tg__send_message"} <= every
    ro = _names(await f.list_tools(principal(mode="full", upstream_modes=(("u_media", "read"),))))
    assert "media__veo_create" not in ro and "media__imagen_run" not in ro
    nosend = _names(await f.list_tools(principal(mode="full", upstream_modes=(("tg", "nosend"),))))
    assert "tg__send_message" not in nosend


def test_most_restrictive_rule_wins() -> None:
    p = principal(upstream_modes=(("u_tg", "nosend"), ("tg", "read")))
    assert upstream_mode(p, "u_tg", "tg") == "read"
    assert upstream_mode(p, "u_media", "media") == "on"


def test_rules_file_maps_device_and_client(tmp_path: Path) -> None:
    rules = AccessRules.for_data_dir(tmp_path)
    dev, conn = uuid.uuid4(), uuid.uuid4()
    rules.set_mode(device_key(dev), "u_tg", "off")
    rules.set_mode(client_key(conn), "u_media", "read")
    assert set(rules.modes_for(dev, conn)) == {("u_tg", "off"), ("u_media", "read")}
    assert rules.modes_for(uuid.uuid4(), None) == ()
    assert oct((tmp_path / "panel" / "access.json").stat().st_mode & 0o777) == "0o600"
    rules.set_mode(device_key(dev), "u_tg", "on")  # "on" removes the rule
    assert rules.modes_for(dev, None) == ()
    (tmp_path / "panel" / "access.json").write_text("{broken")
    assert rules.modes_for(dev, conn) == ()  # unreadable: restricts nothing
