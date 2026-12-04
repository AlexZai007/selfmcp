"""M6 (ARCH §14.1, ADR 0076): while the updater holds maintenance mode, every tool call
gets the retryable "updating" answer and nothing runs; listing tools still works, so
clients stay connected; turning it off restores calls on the same session."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from selfmcp_core.contracts.updater import MAINTENANCE_MESSAGE, Maintenance
from selfmcp_server.mcp_front.testing import client, serve
from selfmcp_server.ops.update import StaticMaintenance

from .conftest import build_stack

pytestmark = pytest.mark.m6


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_tool_calls_wait_during_maintenance(settings, mode):
    flag = StaticMaintenance(Maintenance(on=True, reason="update", since=datetime.now(UTC)))
    s = build_stack(settings, maintenance=flag)
    await s.sync()
    await s.store.set_manual_pin("notes_search", True)
    async with serve(s.app) as url, client(url, "tok-full", mode=mode) as c:
        listed = [t.name for t in (await c.list_tools()).tools]
        assert "notes_search" in listed  # discovery keeps working
        for name, args in (("notes_search", {"query": "x"}),
                           ("search_tools", {"query": "video"}),
                           ("call_tool", {"name": "media__veo_create",
                                          "arguments": {"prompt": "a cat"}})):
            r = await c.call_tool(name, args)
            assert r.is_error, name
            assert r.structured_content == {"error": "maintenance", "retryable": True,
                                            "retry_after_s": 120,
                                            "message": MAINTENANCE_MESSAGE}
        assert s.calllog.records == []  # nothing ran, so nothing was logged
        await flag.set(Maintenance(on=False))
        r = await c.call_tool("notes_search", {"query": "x"})
        assert not r.is_error, r.content


async def test_no_guard_means_no_maintenance(stack):
    async with serve(stack.app) as url, client(url, "tok-full") as c:
        r = await c.call_tool("search_tools", {"query": "video"})
        assert not r.is_error
