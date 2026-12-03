"""A tiny stdio MCP server used by bridge tests (standard library only)."""

import json
import os
import sys


def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    msg = json.loads(line)
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": msg["params"].get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "0"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [
            {"name": "echo", "description": "Echo text.",
             "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]}})
    elif method == "tools/call":
        args = msg["params"].get("arguments", {})
        if args.get("text") == "notify-first":
            send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        if args.get("text") == "env":
            out = json.dumps(sorted(k for k in os.environ if k.startswith("SELFMCP_")))
        elif args.get("text") == "garbage":
            sys.stdout.write("not json\n")
            sys.stdout.flush()
            send({"jsonrpc": "2.0", "id": "unknown-id", "result": {}})
            out = "garbage"
        else:
            out = args.get("text", "")
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"content": [{"type": "text", "text": out}]}})
    elif method == "exit":
        sys.exit(3)
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no"}})
