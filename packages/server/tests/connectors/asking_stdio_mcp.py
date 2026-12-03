"""A stdio MCP connector that asks its client a question (test child for the bridge).

``ask`` sends ``elicitation/create`` only when the client declared elicitation at
``initialize``; otherwise it answers "cannot ask" at once, as an SDK server would.
"""

from __future__ import annotations

import json
import sys
from typing import Any

FORM = {"type": "object", "required": ["folder"], "properties": {
    "folder": {"type": "string", "enum": ["Inbox", "Archive"]}}}


def send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main() -> None:
    can_ask = False
    waiting: dict[str, Any] = {}  # our request id -> the tools/call id it belongs to
    n = 0
    for line in sys.stdin:
        msg = json.loads(line)
        mid, method = msg.get("id"), msg.get("method")
        if method is None:  # the client's answer to our question
            call_id = waiting.pop(msg.get("id"), None)
            if call_id is None:
                continue
            got = msg.get("result") or {}
            if got.get("action") == "accept":
                text = f"searched {got['content']['folder']}"
                send({"jsonrpc": "2.0", "id": call_id,
                      "result": {"content": [{"type": "text", "text": text}]}})
            else:
                send({"jsonrpc": "2.0", "id": call_id,
                      "error": {"code": -32000, "message": f"user said {got.get('action')}"}})
        elif method == "initialize":
            can_ask = "elicitation" in (msg["params"].get("capabilities") or {})
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "asking", "version": "0"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [
                {"name": "ask", "description": "Ask", "inputSchema": {"type": "object"}}]}})
        elif method == "tools/call":
            if not can_ask:
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": "cannot ask"}], "isError": True}})
                continue
            n += 1
            waiting[f"q{n}"] = mid
            send({"jsonrpc": "2.0", "id": f"q{n}", "method": "elicitation/create", "params": {
                "message": "Which folder should be searched?", "requestedSchema": FORM}})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no"}})


if __name__ == "__main__":
    main()
