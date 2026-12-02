"""Parse client transcripts into ``ObservedCall`` lists, final text and usage.

- Claude Code: ``claude -p --output-format stream-json --verbose`` (one JSON event per line).
- Codex: ``codex exec --json`` (``item.*`` / ``turn.*`` events, one per line).

Tool names are mapped to canonical names: the hub (MCP server ``self``) exposes
``<ns>__<tool>`` and service tools; ``call_tool(name=...)`` is recorded as a call of its
target. In the baseline arm each fixture service is its own MCP server ``<ns>``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from selfmcp_eval.observations import SERVICE_TOOLS, ObservedCall, Usage

HUB_SERVER = "self"
_JOB = re.compile(r"\bj_[A-Za-z0-9_\-]{4,}")
_DRAFT = re.compile(r"\bd_[A-Za-z0-9_\-]{4,}")
_UNKNOWN_TOOL = re.compile(r"no such tool|unknown tool|tool .{0,40}not found|not_found",
                           re.IGNORECASE)
_VALIDATION = re.compile(r"invalid arguments|validation|does not match|is not of type|"
                         r"required property|schema", re.IGNORECASE)


@dataclass
class Transcript:
    calls: list[ObservedCall] = field(default_factory=list)
    final_text: str = ""
    usage: Usage = field(default_factory=Usage)
    is_error: bool = False
    tools_offered: list[str] = field(default_factory=list)
    init_seen: bool = False
    mcp_servers: list[dict[str, Any]] = field(default_factory=list)


def map_tool_name(raw: str, args: dict[str, Any] | None,
                  hub_server: str = HUB_SERVER) -> tuple[str, str, dict[str, Any] | None]:
    """Return (canonical tool, kind, args) for a client-side tool name."""
    if raw.startswith("mcp__"):
        server, _, tool = raw[len("mcp__"):].partition("__")
        return map_mcp_tool(server, tool, args, hub_server)
    return raw, "client", args


def map_mcp_tool(server: str, tool: str, args: dict[str, Any] | None,
                 hub_server: str = HUB_SERVER) -> tuple[str, str, dict[str, Any] | None]:
    if server == hub_server:
        if tool == "call_tool":
            a = args or {}
            target = str(a.get("name") or "")
            inner = a.get("arguments")
            if isinstance(inner, str):
                try:
                    inner = json.loads(inner)
                except ValueError:
                    inner = {"_raw": inner}
            if inner is None:
                inner = {k: v for k, v in a.items() if k != "name"}
            return target or "call_tool", "upstream" if target else "service", (
                inner if isinstance(inner, dict) else {"_raw": inner})
        if tool in SERVICE_TOOLS:
            return tool, "service", args
        return tool, "upstream", args
    return f"{server}__{tool}", "upstream", args


def status_from_result(text: str, is_error: bool) -> str:
    if is_error:
        return "hallucinated" if _UNKNOWN_TOOL.search(text) else "error"
    low = text.lower()
    if "pending_confirmation" in low or "not sent yet" in low:
        return "pending_confirmation"
    if "still running" in low or '"status": "running"' in low or '"status":"running"' in low:
        return "running"
    return "ok"


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    if isinstance(content, dict):
        return json.dumps(content)
    return ""


def _apply_result(call: ObservedCall, text: str, is_error: bool) -> None:
    call.result_text = text[:2000]
    call.status = status_from_result(text, is_error)
    if call.status == "error" and _VALIDATION.search(text):
        call.error_code = "invalid_arguments"
    if m := _JOB.search(text):
        call.job_id = m.group(0)
    if m := _DRAFT.search(text):
        call.draft_id = m.group(0)
    if call.status == "hallucinated":
        call.kind = "unknown" if call.kind == "upstream" else call.kind


def iter_json_lines(lines: Iterable[str]) -> Iterable[dict[str, Any]]:
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


def parse_claude_stream(lines: Iterable[str], hub_server: str = HUB_SERVER) -> Transcript:
    tr = Transcript()
    pending: dict[str, ObservedCall] = {}
    last_text = ""
    for ev in iter_json_lines(lines):
        kind = ev.get("type")
        if kind == "system" and ev.get("subtype") == "init":
            tr.init_seen = True
            tr.tools_offered = [str(t) for t in ev.get("tools", [])]
            tr.mcp_servers = [s for s in ev.get("mcp_servers", []) if isinstance(s, dict)]
        elif kind == "assistant":
            msg = ev.get("message") or {}
            usage = msg.get("usage") or {}
            if usage and tr.usage.first_turn_input_tokens is None:
                tr.usage.first_turn_input_tokens = int(
                    usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
                    + usage.get("cache_creation_input_tokens", 0))
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    raw_args = block.get("input")
                    args = raw_args if isinstance(raw_args, dict) else None
                    tool, ckind, cargs = map_tool_name(str(block.get("name", "")), args,
                                                       hub_server)
                    call = ObservedCall(tool=tool, kind=ckind,  # type: ignore[arg-type]
                                        status="ok", source="transcript", args=cargs)
                    tr.calls.append(call)
                    pending[str(block.get("id"))] = call
                elif block.get("type") == "text" and block.get("text"):
                    last_text = str(block["text"])
        elif kind == "user":
            msg = ev.get("message") or {}
            content = msg.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    done = pending.pop(str(block.get("tool_use_id")), None)
                    if done is not None:
                        _apply_result(done, _result_text(block.get("content")),
                                      bool(block.get("is_error")))
        elif kind == "result":
            tr.is_error = bool(ev.get("is_error")) or ev.get("subtype") not in (None, "success")
            if isinstance(ev.get("result"), str):
                tr.final_text = ev["result"]
            usage = ev.get("usage") or {}
            tr.usage.input_tokens = int(usage.get("input_tokens", 0))
            tr.usage.output_tokens = int(usage.get("output_tokens", 0))
            tr.usage.cache_read_tokens = int(usage.get("cache_read_input_tokens", 0))
            tr.usage.cache_creation_tokens = int(usage.get("cache_creation_input_tokens", 0))
            if ev.get("total_cost_usd") is not None:
                tr.usage.cost_usd = float(ev["total_cost_usd"])
            if ev.get("duration_ms") is not None:
                tr.usage.duration_ms = int(ev["duration_ms"])
            if ev.get("num_turns") is not None:
                tr.usage.num_turns = int(ev["num_turns"])
    if not tr.final_text:
        tr.final_text = last_text
    return tr


def parse_codex_jsonl(lines: Iterable[str], hub_server: str = HUB_SERVER) -> Transcript:
    tr = Transcript()
    seen: dict[str, ObservedCall] = {}
    turns = 0
    for ev in iter_json_lines(lines):
        kind = str(ev.get("type", ""))
        item = ev.get("item") if isinstance(ev.get("item"), dict) else None
        if item is not None and item.get("type") == "mcp_tool_call":
            item_id = str(item.get("id", len(seen)))
            raw_args = item.get("arguments")
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except ValueError:
                    raw_args = {"_raw": raw_args}
            call = seen.get(item_id)
            if call is None:
                tool, ckind, cargs = map_mcp_tool(str(item.get("server", "")),
                                                  str(item.get("tool", "")),
                                                  raw_args if isinstance(raw_args, dict)
                                                  else None, hub_server)
                call = ObservedCall(tool=tool, kind=ckind,  # type: ignore[arg-type]
                                    status="ok", source="transcript", args=cargs)
                seen[item_id] = call
                tr.calls.append(call)
            if kind == "item.completed":
                result = item.get("result") or {}
                err = item.get("error")
                text = _result_text(result.get("content") if isinstance(result, dict)
                                    else result)
                if err:
                    text = f"{text}\n{err.get('message') if isinstance(err, dict) else err}"
                failed = bool(err) or item.get("status") == "failed" or bool(
                    isinstance(result, dict) and result.get("is_error"))
                _apply_result(call, text, failed)
        elif item is not None and item.get("type") == "agent_message" and kind == "item.completed":
            tr.final_text = str(item.get("text", ""))
        elif kind == "turn.completed":
            turns += 1
            usage = ev.get("usage") or {}
            inp = int(usage.get("input_tokens", 0))
            tr.usage.input_tokens += inp
            tr.usage.cache_read_tokens += int(usage.get("cached_input_tokens", 0))
            tr.usage.output_tokens += int(usage.get("output_tokens", 0))
            if tr.usage.first_turn_input_tokens is None:
                tr.usage.first_turn_input_tokens = inp
        elif kind in ("turn.failed", "error"):
            tr.is_error = True
    tr.usage.num_turns = turns or None
    return tr
