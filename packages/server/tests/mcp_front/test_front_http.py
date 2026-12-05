"""End to end over real HTTP: modern (2026-07-28) and legacy (initialize) SDK clients."""

from __future__ import annotations

import asyncio
import json

import anyio
import httpx
import mcp_types as types
import pytest

from selfmcp_server.mcp_front.instructions import RULES
from selfmcp_server.mcp_front.service_tools import SERVICE_TOOL_NAMES
from selfmcp_server.mcp_front.testing import client, serve

pytestmark = pytest.mark.timeout(60)


def _names(result: types.ListToolsResult) -> list[str]:
    return [t.name for t in result.tools]


def _payload(r: types.CallToolResult) -> dict:
    assert r.structured_content is not None, r.content
    return r.structured_content


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_round_trip_both_eras(stack, mode):
    await stack.store.set_manual_pin("notes_search", True)
    async with serve(stack.app) as url, client(url, "tok-compact", mode=mode,
                                                client_name="codex-mcp-client") as c:
        expected_era = "2026-07-28" if mode == "auto" else None
        if expected_era:
            assert c.protocol_version == expected_era
        else:
            assert c.protocol_version != "2026-07-28"
        icons = c.server_info.icons or []  # brand mark (MCP Implementation.icons)
        assert icons and icons[0].src.startswith("data:image/svg+xml;base64,")
        instr = c.instructions or ""
        head = instr[:512]
        for rule in RULES:
            assert rule in head
        assert len(instr) <= 6000  # codex budget
        listed = _names(await c.list_tools())
        assert listed[:7] == list(SERVICE_TOOL_NAMES)
        assert listed[7:] == ["notes_search"]
        r = await c.call_tool("search_tools", {"query": "видео"})
        assert not r.is_error
        names = [t["name"] for t in _payload(r)["tools"]]
        assert "media__veo_create" in names
        r = await c.call_tool("call_tool", {"name": "media__veo_create",
                                            "arguments": {"prompt": "a cat"}})
        assert not r.is_error, r.content
        assert _payload(r)["args"] == {"prompt": "a cat"}


async def test_tools_list_differs_per_principal(stack):
    async with serve(stack.app) as url:
        async with client(url, "tok-compact") as c:
            compact = _names(await c.list_tools())
        async with client(url, "tok-full", client_name="claude-code") as c:
            full = _names(await c.list_tools())
            tools = (await c.list_tools()).tools
    assert compact == list(SERVICE_TOOL_NAMES)
    assert full[:7] == list(SERVICE_TOOL_NAMES)
    assert {"media__veo_create", "notes_search", "tg__send_message"} <= set(full)
    veo = next(t for t in tools if t.name == "media__veo_create")
    assert veo.description.startswith("SelfMCP (owner's hub)")
    assert "Tags:" in veo.description[:300]


async def test_instructions_budget_per_family(stack):
    async with serve(stack.app) as url:
        for token, budget in (("tok-full", 4000), ("tok-compact", 6000), ("tok-web", 12000)):
            async with client(url, token) as c:
                text = c.instructions or ""
                assert 0 < len(text) <= budget
                assert all(rule in text[:512] for rule in RULES)
                assert "weekly-review" in text


async def test_call_tool_is_forgiving(stack):
    async with serve(stack.app) as url, client(url, "tok-compact") as c:
        # arguments as a JSON string
        r = await c.call_tool("call_tool", {"name": "media__veo_create",
                                            "arguments": json.dumps({"prompt": "x"})})
        assert not r.is_error and _payload(r)["args"] == {"prompt": "x"}
        # flattened arguments (no "arguments" key)
        r = await c.call_tool("call_tool", {"name": "media__veo_create", "prompt": "y"})
        assert not r.is_error and _payload(r)["args"] == {"prompt": "y"}
        # upstream-native name
        r = await c.call_tool("call_tool", {"name": "veo_create", "arguments": {"prompt": "z"}})
        assert not r.is_error and _payload(r)["tool"] == "veo_create"
        # typo in the name
        r = await c.call_tool("call_tool", {"name": "media__veo_crate",
                                            "arguments": {"prompt": "t"}})
        assert not r.is_error
        # "5" for an integer parameter
        r = await c.call_tool("call_tool", {"name": "media__veo_create",
                                            "arguments": {"prompt": "t", "duration_s": "5"}})
        assert not r.is_error and _payload(r)["args"]["duration_s"] == 5
        # unknown -> isError with candidates, not a JSON-RPC error
        r = await c.call_tool("call_tool", {"name": "totally_unknown_thing", "arguments": {}})
        assert r.is_error
        assert _payload(r)["error"] == "unknown_tool"
        # invalid arguments -> isError whose first line says what to change
        r = await c.call_tool("call_tool", {"name": "media__veo_create",
                                            "arguments": {"duration_s": 99}})
        assert r.is_error
        first = r.content[0].text.splitlines()[0]
        assert first.startswith("Invalid arguments for media__veo_create - change")
        assert "Expected:" in r.content[0].text


async def test_unlisted_direct_call_is_routed(stack):
    async with serve(stack.app) as url, client(url, "tok-compact") as c:
        assert "media__veo_create" not in _names(await c.list_tools())
        r = await c.call_tool("media__veo_create", {"prompt": "direct"})
        assert not r.is_error, r.content
        r = await c.call_tool("no_such_tool_anywhere", {})
        assert r.is_error and _payload(r)["error"] == "unknown_tool"
    name, args, ctx = stack.dispatcher.calls[-1]
    assert (name, args, ctx.via) == ("media__veo_create", {"prompt": "direct"},
                                     "direct_unlisted")
    assert any(rec.status == "hallucinated" for rec in stack.calllog.records)


async def test_send_tool_creates_draft(stack):
    async with serve(stack.app) as url, client(url, "tok-compact") as c:
        r = await c.call_tool("call_tool", {"name": "tg__send_message",
                                            "arguments": {"chat": "alice", "text": "hi"}})
        assert not r.is_error
        draft_id = _payload(r)["draft_id"]
        assert stack.providers["tg"].calls == []  # not executed
        r = await c.call_tool("status", {"draft_id": draft_id})
        assert "pending" in r.content[0].text


async def test_list_changed_reaches_modern_and_legacy_within_2s(stack):
    legacy_events: list[object] = []
    got_legacy = asyncio.Event()

    async def on_message(msg: object) -> None:
        if isinstance(msg, types.ToolListChangedNotification):
            legacy_events.append(msg)
            got_legacy.set()

    async with serve(stack.app) as url, \
            client(url, "tok-full", mode="legacy", on_message=on_message) as legacy, \
            client(url, "tok-compact") as modern:
        await legacy.list_tools()
        await asyncio.sleep(0.3)  # legacy client opens its standalone GET stream
        async with modern.listen(tools_list_changed=True) as sub:
            await stack.bus.publish("catalog_changed", 99)
            with anyio.fail_after(2):
                async for event in sub:
                    assert type(event).__name__ == "ToolsListChanged"
                    break
            with anyio.fail_after(2):
                await got_legacy.wait()
    assert legacy_events


async def test_catalog_change_publishes_and_live_capability_map(stack):
    async with serve(stack.app) as url, client(url, "tok-compact") as c:
        before = next(t for t in (await c.list_tools()).tools if t.name == "search_tools")
        async with c.listen(tools_list_changed=True) as sub:
            await stack.store.sync_upstream("u_crm", "crm", [
                __import__("selfmcp_core.testing.fakes", fromlist=["tool_def"]).tool_def(
                    "upsert_contact", "Create or update a contact in the CRM.")])
            with anyio.fail_after(2):
                async for _ in sub:
                    break
        await asyncio.sleep(0)  # view cache is keyed by catalog version
        after = next(t for t in (await c.list_tools()).tools if t.name == "search_tools")
        assert "crm" not in before.description and "crm" in after.description


async def test_requires_bearer_token(stack):
    async with serve(stack.app) as url, httpx.AsyncClient() as http:
        r = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                            headers={"Accept": "application/json, text/event-stream",
                                     "MCP-Protocol-Version": "2026-07-28"})
        assert r.status_code == 401
        assert "resource_metadata=" in r.headers["www-authenticate"]
        assert "/.well-known/oauth-protected-resource/mcp" in r.headers["www-authenticate"]
        r = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                            headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401


async def test_overview_status_skill_connect(stack):
    async with serve(stack.app) as url, client(url, "tok-compact") as c:
        r = await c.call_tool("overview", {})
        text = r.content[0].text
        assert text.startswith("You are talking to the OWNER through ")
        assert "codex-test" not in text.splitlines()[0]  # label is display only (IMP-6)
        assert "Fixture owner" in text and "weekly-review" in text and "media" in text
        assert len(text) <= 6000
        r = await c.call_tool("get_skill", {"name": "weekly-review"})
        assert not r.is_error and "weekly review" in r.content[0].text
        r = await c.call_tool("connect", {"service": "github"})
        assert "panel" in r.content[0].text and not _payload(r)["connected"]
        r = await c.call_tool("connect", {"service": "media"})
        assert _payload(r)["connected"]
        r = await c.call_tool("status", {})
        assert "Vault: unlocked" in r.content[0].text
        r = await c.call_tool("get_tool", {"name": "veo_create"})
        assert _payload(r)["name"] == "media__veo_create"
        assert _payload(r)["input_schema"]["required"] == ["prompt"]
    tools = [rec.tool for rec in stack.calllog.records]
    assert {"overview", "get_skill", "connect", "status", "get_tool"} <= set(tools)
    assert all(rec.args_hash == b"" for rec in stack.calllog.records)  # never args


async def test_catalog_resource(stack):
    async with serve(stack.app) as url, client(url, "tok-compact") as c:
        res = await c.list_resources()
        assert [str(r.uri) for r in res.resources] == ["self://catalog"]
        body = await c.read_resource("self://catalog")
        assert "media__veo_create" in body.contents[0].text
        assert (await c.list_prompts()).prompts == []
