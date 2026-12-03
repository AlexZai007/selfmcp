"""Echo fixture: the simplest on-demand connector (PLAN M2a WS-C4).

Tools: echo, add, slow (long running), greet (shows the injected config), token_fingerprint
(proves a secret slot was injected without revealing it), counter_get / counter_increment
(state in the declared volume, so tests can prove it survives restart and update),
note_send (unlisted in ``effects`` -> ``send``; records the note in the volume).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from selfmcp_connector_sdk import log

READ = ToolAnnotations(readOnlyHint=True)
logger = log.get_logger("fx-echo")


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def build_server(*, greeting: str = "hello", state_dir: Path | None = None) -> MCPServer:
    state = (state_dir or Path(os.environ.get("FX_STATE_DIR", "/var/lib/connector")))
    state_file = state / "echo-state.json"
    srv = MCPServer("fx-echo", version="0.1.0")

    def save(data: dict[str, Any]) -> None:
        state.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(state_file)

    @srv.tool(description="Echo the text back.", annotations=READ)
    def echo(text: str) -> str:
        return text

    @srv.tool(description="Add two integers.", annotations=READ)
    def add(a: int, b: int) -> int:
        return a + b

    @srv.tool(description="Wait the given number of seconds (max 120), then report.",
              annotations=READ)
    async def slow(seconds: float) -> str:
        await asyncio.sleep(max(0.0, min(seconds, 120.0)))
        return f"slept {seconds}s"

    @srv.tool(description="Greet someone with the configured greeting.", annotations=READ)
    def greet(name: str) -> str:
        return f"{greeting}, {name}"

    @srv.tool(description="Short fingerprint of the injected test token, or 'absent'.",
              annotations=READ)
    def token_fingerprint() -> str:
        token = os.environ.get("FX_ECHO_TOKEN", "")
        if not token:
            return "absent"
        log.register_secret(token)
        return "sha256:" + hashlib.sha256(token.encode()).hexdigest()[:12]

    @srv.tool(description="Read the call counter stored in the state volume.",
              annotations=READ)
    def counter_get() -> int:
        return int(_load(state_file).get("counter", 0))

    @srv.tool(description="Increment the call counter stored in the state volume.")
    def counter_increment(by: int = 1) -> int:
        data = _load(state_file)
        data["counter"] = int(data.get("counter", 0)) + by
        save(data)
        return int(data["counter"])

    @srv.tool(description="Record a note as if it were sent somewhere.")
    def note_send(to: str, text: str) -> str:
        data = _load(state_file)
        sent = list(data.get("sent", []))[-99:]
        sent.append({"to": to, "text": text})
        data["sent"] = sent
        save(data)
        logger.info("note recorded for %s", to)
        return f"noted for {to}"

    @srv.tool(name="__health", description="Reserved: health probe for core.")
    def health() -> dict[str, Any]:
        return {"status": "ok"}

    return srv


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="selfmcp_fx_echo")
    p.add_argument("--greeting", default="hello")
    p.add_argument("--state-dir", default=os.environ.get("FX_STATE_DIR", "/var/lib/connector"))
    a = p.parse_args(argv)
    build_server(greeting=a.greeting or "hello", state_dir=Path(a.state_dir)).run()
