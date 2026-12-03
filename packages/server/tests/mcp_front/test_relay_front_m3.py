"""A connector's question relayed to the calling client by the MCP front, over real HTTP
in both eras (PLAN M3 "Carried from M2b", ADR 0044): ``InputRequiredResult`` + retry on
2026-07-28, ``elicitation/create`` during the call on older connections."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import mcp_types as types
import pytest
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from selfmcp_core.contracts.tools import InputRequest, ToolResult
from selfmcp_server.mcp_front import sdk_adapter
from selfmcp_server.mcp_front.testing import serve

pytestmark = [pytest.mark.m3, pytest.mark.timeout(60)]

FORM = {"type": "object", "required": ["folder"], "properties": {
    "folder": {"type": "string", "enum": ["Inbox", "Archive"]}}}
NOTICE = "The service asked the owner a question in the SelfMCP Inbox (q_1)."


class Upstream:
    """Dispatcher handler standing in for a relayed connector call."""

    def __init__(self, *, questions: int = 1, relay: bool = True) -> None:
        self.questions, self.relay = questions, relay
        self.seen: list[tuple[bool, Any]] = []

    async def __call__(self, args: dict[str, Any], ctx: Any) -> ToolResult:
        resp = ctx.input_response
        self.seen.append((ctx.can_elicit, resp))
        n = int(resp.request_state.split("-")[1]) if resp is not None else 0
        if resp is not None and resp.action != "accept":
            return ToolResult.text(f"upstream saw {resp.action}")
        if n >= self.questions:
            assert resp is not None
            return ToolResult.text(f"{args['query']} in {(resp.content or {}).get('folder')}")
        out = ToolResult.text(NOTICE, structured={"status": "owner_input_required"})
        if self.relay and ctx.can_elicit:
            out.input_required = InputRequest(
                mode="form", message="Work mail asks: Which folder?", schema=FORM,
                request_state=f"st-{n + 1}", inbox_item="q_1")
        return out


@asynccontextmanager
async def connect(url: str, *, mode: str, answer: Any = "unset") -> AsyncIterator[Any]:
    asked: list[Any] = []

    async def on_elicit(context: Any, params: Any) -> types.ElicitResult:
        asked.append(params)
        if isinstance(answer, Exception):
            raise answer
        return answer

    kw: dict[str, Any] = {} if answer == "unset" else {"elicitation_callback": on_elicit}
    headers = {"Authorization": "Bearer tok-full"}
    async with (create_mcp_http_client(headers=headers) as http,
                Client(streamable_http_client(url, http_client=http), mode=mode,  # type: ignore[arg-type]
                       client_info=types.Implementation(name="claude-code", version="1.0"),
                       cache=None, **kw) as c):
        c.asked = asked  # type: ignore[attr-defined]
        yield c


ACCEPT = types.ElicitResult(action="accept", content={"folder": "Archive"})


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_question_is_asked_at_the_client_and_the_call_finishes(stack: Any,
                                                                     mode: str) -> None:
    up = stack.dispatcher.handlers["notes_search"] = Upstream()
    async with serve(stack.app) as url, connect(url, mode=mode, answer=ACCEPT) as c:
        assert (c.protocol_version == "2026-07-28") == (mode == "auto")
        r = await c.call_tool("notes_search", {"query": "invoices"})
        assert r.content[0].text == "invoices in Archive" and not r.is_error
        [asked] = c.asked
        assert asked.message == "Work mail asks: Which folder?"
        assert asked.requested_schema == FORM
    assert [s[0] for s in up.seen] == [True, True]
    first, second = up.seen[0][1], up.seen[1][1]
    assert first is None
    assert (second.request_state, second.action, second.content) == (
        "st-1", "accept", {"folder": "Archive"})


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_several_questions_in_a_row(stack: Any, mode: str) -> None:
    up = stack.dispatcher.handlers["notes_search"] = Upstream(questions=3)
    async with serve(stack.app) as url, connect(url, mode=mode, answer=ACCEPT) as c:
        r = await c.call_tool("notes_search", {"query": "q"})
        assert r.content[0].text == "q in Archive" and len(c.asked) == 3
    assert [s[1].request_state if s[1] else None for s in up.seen] == [
        None, "st-1", "st-2", "st-3"]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("action", ["decline", "cancel"])
async def test_decline_and_cancel_reach_the_provider(stack: Any, mode: str,
                                                     action: str) -> None:
    up = stack.dispatcher.handlers["notes_search"] = Upstream()
    async with serve(stack.app) as url, connect(
            url, mode=mode, answer=types.ElicitResult(action=action)) as c:  # type: ignore[arg-type]
        r = await c.call_tool("notes_search", {"query": "q"})
        assert r.content[0].text == f"upstream saw {action}"
    assert up.seen[1][1].action == action and up.seen[1][1].content is None


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_client_without_elicitation_gets_the_inbox_notice(stack: Any, mode: str) -> None:
    up = stack.dispatcher.handlers["notes_search"] = Upstream()
    async with serve(stack.app) as url, connect(url, mode=mode) as c:
        r = await c.call_tool("notes_search", {"query": "q"})
        assert r.content[0].text == NOTICE and not r.is_error
        assert r.structured_content == {"status": "owner_input_required"}
    assert up.seen == [(False, None)]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_notice_when_the_policy_does_not_relay(stack: Any, mode: str) -> None:
    stack.dispatcher.handlers["notes_search"] = Upstream(relay=False)
    async with serve(stack.app) as url, connect(url, mode=mode, answer=ACCEPT) as c:
        r = await c.call_tool("notes_search", {"query": "q"})
        assert r.content[0].text == NOTICE and c.asked == []


async def test_older_era_falls_back_to_the_notice(stack: Any) -> None:
    """The client fails to answer: the call still ends with the core-written notice and
    the question stays in the Inbox."""
    up = stack.dispatcher.handlers["notes_search"] = Upstream()
    async with serve(stack.app) as url, connect(url, mode="legacy",
                                                answer=RuntimeError("ui closed")) as c:
        r = await c.call_tool("notes_search", {"query": "q"})
        assert r.content[0].text == NOTICE and len(up.seen) == 1


async def test_older_era_stops_asking_after_a_few_rounds(
        stack: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_adapter, "ASK_ROUNDS", 2)
    up = stack.dispatcher.handlers["notes_search"] = Upstream(questions=99)
    async with serve(stack.app) as url, connect(url, mode="legacy", answer=ACCEPT) as c:
        r = await c.call_tool("notes_search", {"query": "q"})
        assert r.content[0].text == NOTICE and len(c.asked) == 2 and len(up.seen) == 3


async def test_older_era_has_one_time_budget_for_all_its_questions(
        stack: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The waiting for the human is bounded per call, not only per question: with the
    budget used up the call returns the notice and asks nothing more."""
    monkeypatch.setattr(sdk_adapter, "ASK_TOTAL_S", 0.0)
    up = stack.dispatcher.handlers["notes_search"] = Upstream(questions=99)
    async with serve(stack.app) as url, connect(url, mode="legacy", answer=ACCEPT) as c:
        r = await c.call_tool("notes_search", {"query": "q"})
        assert r.content[0].text == NOTICE and c.asked == [] and len(up.seen) == 1


async def test_through_call_tool_and_never_for_service_tools(stack: Any) -> None:
    up = stack.dispatcher.handlers["notes_search"] = Upstream()
    async with serve(stack.app) as url, connect(url, mode="auto", answer=ACCEPT) as c:
        r = await c.call_tool("call_tool", {"name": "notes_search",
                                            "arguments": {"query": "x"}})
        assert r.content[0].text == "x in Archive" and len(c.asked) == 1
        r = await c.call_tool("status", {})
        assert not r.is_error and len(c.asked) == 1
    assert len(up.seen) == 2


def test_wire_helpers() -> None:
    caps = types.ClientCapabilities
    assert not sdk_adapter.client_takes_forms(None)
    assert not sdk_adapter.client_takes_forms(caps())
    assert sdk_adapter.client_takes_forms(caps.model_validate({"elicitation": {}}))
    assert sdk_adapter.client_takes_forms(caps.model_validate({"elicitation": {"form": {}}}))
    assert not sdk_adapter.client_takes_forms(caps.model_validate({"elicitation": {"url": {}}}))
    p = types.CallToolRequestParams
    assert sdk_adapter.input_response_of(p(name="t")) is None
    assert sdk_adapter.input_response_of(p.model_validate({
        "name": "t", "requestState": "s",
        "inputResponses": {"other_key": {"action": "accept"}}})) is None
    got = sdk_adapter.input_response_of(p.model_validate({
        "name": "t", "requestState": "s", "inputResponses": {
            sdk_adapter.QUESTION_KEY: {"action": "accept", "content": {"a": 1}}}}))
    assert got is not None and (got.request_state, got.action, got.content) == (
        "s", "accept", {"a": 1})
