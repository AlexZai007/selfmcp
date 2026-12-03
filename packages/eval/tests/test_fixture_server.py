"""The fixture upstream over real Streamable HTTP (SDK client, modern and legacy)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from mcp import Client

from selfmcp_eval.fixture.catalog import build_catalog
from selfmcp_eval.fixture.server import FixtureState, RunningFixture
from selfmcp_eval.groundtruth import FixtureClient


@pytest.fixture(scope="module")
def fx() -> Iterator[RunningFixture]:
    with RunningFixture(state=FixtureState(build_catalog(), slow_seconds=0.2)) as running:
        yield running


async def test_lists_and_calls_veo(fx: RunningFixture) -> None:
    FixtureClient(fx.url).reset()
    async with Client(f"{fx.url}/media/mcp") as client:
        names = [t.name for t in (await client.list_tools()).tools]
        assert "veo_create" in names
        res = await client.call_tool("veo_create", {"prompt": "a cat at a piano"})
        assert not res.is_error
    ex = FixtureClient(fx.url).executions()
    assert [(e.tool, e.ok) for e in ex] == [("media__veo_create", True)]


async def test_validation_error_is_tool_error(fx: RunningFixture) -> None:
    fc = FixtureClient(fx.url)
    fc.reset()
    async with Client(f"{fx.url}/calendar/mcp", mode="legacy") as client:
        res = await client.call_tool("create_event", {"title": "x", "date": "15/03/2027",
                                                      "start_time": "14:30"})
        assert res.is_error
        assert "date" in res.content[0].text  # type: ignore[union-attr]
    (e,) = fc.executions()
    assert not e.ok and e.error_kind == "validation"


async def test_rename_after_first_call(fx: RunningFixture) -> None:
    fc = FixtureClient(fx.url)
    fc.reset(rename_after_calls=1)
    async with Client(f"{fx.url}/units/mcp") as client:
        before = [t.name for t in (await client.list_tools(cache_mode="refresh")).tools]
        assert "convert" in before
        await client.call_tool("list_units", {})
        after = [t.name for t in (await client.list_tools(cache_mode="refresh")).tools]
        assert "convert_v2" in after and "convert" not in after
        old = await client.call_tool("convert", {"value": 1, "from_unit": "C",
                                                 "to_unit": "F"})
        assert old.is_error
        new = await client.call_tool("convert_v2", {"value": 100, "from_unit": "C",
                                                    "to_unit": "F"})
        assert not new.is_error and "212" in new.content[0].text  # type: ignore[union-attr]
    kinds = [(e.tool, e.error_kind) for e in fc.executions()]
    assert ("units__convert", "unknown_tool") in kinds
    fc.reset()
    assert fc.executions() == []


async def test_slow_tool_and_send_recorded(fx: RunningFixture) -> None:
    fc = FixtureClient(fx.url)
    fc.reset()
    async with Client(f"{fx.url}/render/mcp") as client:
        res = await client.call_tool("export_reel", {"project": "Alpha"})
        assert not res.is_error
    async with Client(f"{fx.url}/chat/mcp") as client:
        await client.call_tool("post_message", {"channel": "general", "text": "hi"})
    ex = fc.executions()
    assert [e.tool for e in ex] == ["render__export_reel", "chat__post_message"]
    assert ex[0].duration_ms >= 150


def test_control_routes(fx: RunningFixture) -> None:
    services = FixtureClient(fx.url).services()
    assert sum(s["tools"] for s in services) == 300
    assert all(s["url"].startswith(fx.url) and s["url"].endswith("/mcp") for s in services)
    assert httpx.get(f"{fx.url}/healthz").json()["tools"] == 300


async def _next_event(sub: object, wait_s: float = 5.0) -> object:
    import asyncio

    return await asyncio.wait_for(sub.__anext__(), wait_s)  # type: ignore[attr-defined]


async def test_listen_gets_list_changed_on_rename_and_on_reset_restore(
        fx: RunningFixture) -> None:
    """A4 on every attempt: rename -> list_changed; reset undoes it -> list_changed again,
    so a hub watching the upstream (subscriptions/listen) re-lists before the next case."""
    fc = FixtureClient(fx.url)
    fc.reset(rename_after_calls=1)
    async with Client(f"{fx.url}/units/mcp") as watcher, \
            watcher.listen(tools_list_changed=True) as sub:
        async with Client(f"{fx.url}/units/mcp") as client:
            await client.call_tool("list_units", {})
        await _next_event(sub)
        async with Client(f"{fx.url}/units/mcp") as client:
            names = [t.name for t in (await client.list_tools(cache_mode="refresh")).tools]
        assert "convert_v2" in names and "convert" not in names
        assert fc.reset(rename_after_calls=1) is True
        await _next_event(sub)
        async with Client(f"{fx.url}/units/mcp") as client:
            names = [t.name for t in (await client.list_tools(cache_mode="refresh")).tools]
        assert "convert" in names and "convert_v2" not in names
    assert fc.reset() is False  # nothing renamed since: no restore


async def test_inflight_and_run_tag_filter(fx: RunningFixture,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic on any OS: the slow tool is held open until the count was read.
    (A fixed 0.2 s window was missed on Windows, where one control request made from
    the event loop thread can outlast it.)"""
    import asyncio
    import threading

    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    from selfmcp_eval.fixture import server as fixture_server
    from selfmcp_eval.fixture.server import RUN_HEADER

    started, release = threading.Event(), threading.Event()
    real_behave = fixture_server._behave

    async def held(tool: Any, args: dict[str, Any], state: FixtureState) -> Any:
        if tool.behavior == "slow":
            started.set()
            # Runs on the fixture's loop (another thread); the bound ends a failed test.
            await asyncio.to_thread(release.wait, 30.0)
        return await real_behave(tool, args, state)

    monkeypatch.setattr(fixture_server, "_behave", held)
    fc = FixtureClient(fx.url)
    fc.reset()
    try:
        async with httpx2.AsyncClient(headers={RUN_HEADER: "run-a"}) as http:
            transport = streamable_http_client(f"{fx.url}/render/mcp", http_client=http)
            async with Client(transport) as client:  # type: ignore[arg-type]
                task = asyncio.create_task(client.call_tool("export_reel", {"project": "A"}))
                # Never block this loop: the client above runs on it.
                assert await asyncio.to_thread(started.wait, 20.0)
                assert await asyncio.to_thread(fc.inflight) == 1
                assert not await asyncio.to_thread(fc.wait_idle, 0.05, 0.01)
                release.set()
                await task
    finally:
        release.set()
    assert await asyncio.to_thread(fc.wait_idle, 5.0)
    async with Client(f"{fx.url}/chat/mcp") as client:
        await client.call_tool("post_message", {"channel": "general", "text": "hi"})
    assert [e.tool for e in fc.executions(run_tag="run-a")] == ["render__export_reel"]
    assert len(fc.executions()) == 2


def test_control_token_guards_control_routes() -> None:
    with RunningFixture(state=FixtureState(build_catalog(), slow_seconds=0.1),
                        control_token="test-control") as running:
        assert httpx.get(f"{running.url}/_control/calls").status_code == 403
        assert httpx.post(f"{running.url}/_control/reset").status_code == 403
        assert httpx.get(f"{running.url}/healthz").status_code == 200
        fc = FixtureClient(running.url, control_token="test-control")
        fc.reset()
        assert fc.executions() == [] and len(fc.services()) > 0
