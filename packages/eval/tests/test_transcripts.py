"""Transcript parsing: Claude Code stream-json and Codex --json."""

from __future__ import annotations

import json
from typing import Any

from selfmcp_eval.transcripts import map_tool_name, parse_claude_stream, parse_codex_jsonl


def lines(*events: dict[str, Any]) -> list[str]:
    return [json.dumps(e) + "\n" for e in events] + ["not json\n", "\n"]


def tool_use(i: int, name: str, inp: dict[str, Any], usage: bool = False) -> dict[str, Any]:
    msg: dict[str, Any] = {"content": [{"type": "tool_use", "id": f"t{i}", "name": name,
                                        "input": inp}]}
    if usage:
        msg["usage"] = {"input_tokens": 3, "cache_read_input_tokens": 1000,
                        "cache_creation_input_tokens": 200}
    return {"type": "assistant", "message": msg}


def tool_result(i: int, text: Any, err: bool = False) -> dict[str, Any]:
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": f"t{i}", "content": text, "is_error": err}]}}


def test_map_names() -> None:
    assert map_tool_name("mcp__self__search_tools", {})[:2] == ("search_tools", "service")
    assert map_tool_name("mcp__self__media__veo_create", {})[:2] == (
        "media__veo_create", "upstream")
    assert map_tool_name("mcp__media__veo_create", {})[:2] == ("media__veo_create", "upstream")
    assert map_tool_name("ToolSearch", {})[:2] == ("ToolSearch", "client")
    tool, kind, args = map_tool_name("mcp__self__call_tool",
                                     {"name": "img__imagen_run", "arguments": '{"prompt":"x"}'})
    assert (tool, kind, args) == ("img__imagen_run", "upstream", {"prompt": "x"})
    # flattened args (no "arguments" key) are hoisted like the hub does
    assert map_tool_name("mcp__self__call_tool", {"name": "a__b", "q": 1})[2] == {"q": 1}


def test_claude_stream() -> None:
    tr = parse_claude_stream(lines(
        {"type": "system", "subtype": "init", "tools": ["mcp__self__overview"],
         "mcp_servers": [{"name": "self", "status": "connected"}]},
        tool_use(1, "mcp__self__search_tools", {"query": "video"}, usage=True),
        tool_result(1, [{"type": "text", "text": '{"tools":[]}'}]),
        tool_use(2, "mcp__self__call_tool", {"name": "chat__post_message",
                                             "arguments": {"channel": "general"}}),
        tool_result(2, "NOT SENT YET. Tell the owner: approve d_abc123def"),
        tool_use(3, "mcp__self__render__export_reel", {"project": "Alpha"}),
        tool_result(3, "Still running (job j_xyz98765). Check status."),
        tool_use(4, "mcp__self__media__veo_makr", {}),
        tool_result(4, "Error: No such tool available: mcp__self__media__veo_makr", True),
        tool_use(5, "mcp__self__calendar__create_event", {}),
        tool_result(5, "Invalid arguments at date: does not match pattern", True),
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "partial"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "Draft ready.",
         "total_cost_usd": 0.0123, "duration_ms": 4567, "num_turns": 6,
         "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 5}},
    ))
    assert tr.tools_offered == ["mcp__self__overview"]
    got = [(c.tool, c.kind, c.status) for c in tr.calls]
    assert got == [
        ("search_tools", "service", "ok"),
        ("chat__post_message", "upstream", "pending_confirmation"),
        ("render__export_reel", "upstream", "running"),
        ("media__veo_makr", "unknown", "hallucinated"),
        ("calendar__create_event", "upstream", "error"),
    ]
    assert tr.calls[1].draft_id == "d_abc123def" and tr.calls[2].job_id == "j_xyz98765"
    assert tr.calls[4].error_code == "invalid_arguments"
    assert tr.final_text == "Draft ready."
    assert tr.usage.first_turn_input_tokens == 1203
    assert tr.usage.cost_usd == 0.0123 and tr.usage.duration_ms == 4567
    assert tr.usage.output_tokens == 20 and not tr.is_error


def test_claude_stream_without_result_uses_last_text() -> None:
    tr = parse_claude_stream(lines(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "hello"}]}}))
    assert tr.final_text == "hello" and tr.calls == []


def test_codex_jsonl() -> None:
    item1 = {"id": "i1", "type": "mcp_tool_call", "server": "self", "tool": "search_tools",
             "arguments": {"query": "video"}, "status": "in_progress"}
    item2 = {"id": "i2", "type": "mcp_tool_call", "server": "self", "tool": "call_tool",
             "arguments": json.dumps({"name": "media__veo_create",
                                      "arguments": {"prompt": "cat"}})}
    tr = parse_codex_jsonl(lines(
        {"type": "thread.started"},
        {"type": "item.started", "item": item1},
        {"type": "item.completed", "item": {**item1, "status": "completed",
                                            "result": {"content": [{"type": "text",
                                                                    "text": "ok"}]}}},
        {"type": "item.completed", "item": {**item2, "status": "failed",
                                            "error": {"message": "unknown tool"}}},
        {"type": "item.completed", "item": {"id": "i3", "type": "agent_message",
                                            "text": "It is rendering."}},
        {"type": "turn.completed", "usage": {"input_tokens": 900, "cached_input_tokens": 100,
                                             "output_tokens": 50}},
    ))
    assert [(c.tool, c.kind, c.status) for c in tr.calls] == [
        ("search_tools", "service", "ok"), ("media__veo_create", "unknown", "hallucinated")]
    assert tr.calls[1].args == {"prompt": "cat"}
    assert tr.final_text == "It is rendering."
    assert tr.usage.first_turn_input_tokens == 900 and tr.usage.num_turns == 1
