"""Fake ``claude -p`` used by harness tests. Never calls a model.

Reads ``--mcp-config`` like Claude Code, picks a plan from ``FAKE_CLAUDE_PLAN`` (JSON map:
prompt substring -> {"steps": [{"tool": "<ns>__<tool>", "args": {...},
"hub_status": "ok|pending_confirmation|running"}], "final": "..."}) and prints
``stream-json`` events.

- Baseline arm (one MCP server per namespace): calls the fixture over real MCP.
- Hub arm (server ``self``): plays a minimal hub. It resolves the bearer token to its
  ``eval_run_id`` in Postgres (``FAKE_DB_URL``), writes a ``tool_call`` row, and forwards
  ``ok`` calls to the fixture (``FAKE_FIXTURE_URL``); drafts are not forwarded.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any


def emit(event: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


async def call_mcp(url: str, tool: str, args: dict[str, Any],
                   headers: dict[str, str] | None = None) -> tuple[str, bool]:
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    # like Claude Code: send the headers from --mcp-config (the baseline's run tag)
    async with httpx2.AsyncClient(headers=headers or {}, timeout=30) as http:
        transport = streamable_http_client(url, http_client=http)
        async with Client(transport) as client:  # type: ignore[arg-type]
            res = await client.call_tool(tool, args)
    text = "\n".join(getattr(c, "text", "") for c in res.content)
    return text, bool(res.is_error)


def hub_record(token: str, tool: str, status: str) -> None:
    import psycopg

    digest = hashlib.sha256(token.encode()).digest()
    with psycopg.connect(os.environ["FAKE_DB_URL"], autocommit=True) as conn:
        row = conn.execute(
            "SELECT c.eval_run_id, c.family, c.mode FROM token t JOIN client_connection c "
            "ON c.id = t.client_connection_id WHERE t.hash = %s", (digest,)).fetchone()
        if row is None:
            raise SystemExit("unknown token")
        conn.execute(
            "INSERT INTO tool_call (call_id, client_family, client_mode, protocol_version, "
            "tool, upstream, tier, via, args_hash, args_size, duration_ms, status, "
            "eval_run_id) VALUES (%s,%s,%s,'2026-07-28',%s,%s,'catalog','call_tool',"
            "'\\x00',2,12,%s,%s)",
            ("c_fake", row[1], row[2], tool, tool.split("__")[0], status, row[0]))


async def main(prompt: str, servers: dict[str, Any], builtins: list[str]) -> None:
    plan_map = json.loads(os.environ["FAKE_CLAUDE_PLAN"])
    plan = next(v for k, v in plan_map.items() if k in prompt)
    emit({"type": "system", "subtype": "init", "tools": builtins, "mcp_servers": [
        {"name": n, "status": "connected"} for n in servers]})
    for i, step in enumerate(plan["steps"]):
        tool, args = step["tool"], step.get("args", {})
        ns, native = tool.split("__", 1)
        if "self" in servers:
            token = servers["self"]["headers"]["Authorization"].split(" ", 1)[1]
            status = step.get("hub_status", "ok")
            hub_record(token, tool, status)
            if status == "ok":
                text, err = await call_mcp(f"{os.environ['FAKE_FIXTURE_URL']}/{ns}/mcp",
                                           native, args)
            elif status == "pending_confirmation":
                text, err = "NOT SENT YET. Draft d_fake1234 awaits approval.", False
            else:
                text, err = "Still running (job j_fake1234).", False
            name, inp = "mcp__self__call_tool", {"name": tool, "arguments": args}
        else:
            text, err = await call_mcp(servers[ns]["url"], native, args,
                                       servers[ns].get("headers"))
            name, inp = f"mcp__{ns}__{native}", args
        use_id = f"toolu_{i}"
        emit({"type": "assistant", "message": {
            "content": [{"type": "tool_use", "id": use_id, "name": name, "input": inp}],
            "usage": {"input_tokens": 100, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0}}})
        emit({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": use_id, "content": text,
             "is_error": err}]}})
    emit({"type": "assistant", "message": {"content": [{"type": "text",
                                                         "text": plan["final"]}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": plan["final"],
          "total_cost_usd": 0.0, "duration_ms": 1000, "num_turns": len(plan["steps"]) + 1,
          "usage": {"input_tokens": 100, "output_tokens": 10}})


if __name__ == "__main__":
    _argv = sys.argv[1:]
    _config = Path(_argv[_argv.index("--mcp-config") + 1]).read_text(encoding="utf-8")
    _tools = _argv[_argv.index("--tools") + 1] if "--tools" in _argv else ""
    # like Claude Code: the init event lists the built-ins that --tools enabled
    asyncio.run(main(_argv[_argv.index("-p") + 1], json.loads(_config)["mcpServers"],
                     [t for t in _tools.split(",") if t]))
