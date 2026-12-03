"""Event burst fixture (PLAN M2a C4; ARCH §4.9, ADR 0020 #23).

Emits the declared ``burst.tick`` event through the bridge as fast (or as slowly) as asked,
with padding up to the 16 KB event limit, so core's caps (20/s, 5,000 rows, 20 MB) can be
proven. ``burst.note`` is a sensitive event for rule and preview tests. Emission errors
(bridge refusing, bridge gone) are counted, never raised: a flood must not crash the tool.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from selfmcp_connector_sdk import bridge

MAX_PAD = 16_000
Emitter = Callable[[str, Mapping[str, Any]], Awaitable[None]]


@dataclass
class Counters:
    sent: int = 0
    failed: int = 0
    last_error: str = ""


async def run_burst(emit: Emitter, counters: Counters, *, count: int, size: int = 64,
                    rate: int = 0, kind: str = "tick", start: int = 0) -> Counters:
    pad = "x" * max(0, min(size, MAX_PAD))
    delay = 1.0 / rate if rate > 0 else 0.0
    for i in range(count):
        data: dict[str, Any]
        if kind == "note":
            ev, data = "burst.note", {"preview": f"note {start + i}"[:280]}
        else:
            ev, data = "burst.tick", {"n": start + i, "pad": pad}
        try:
            await emit(ev, data)
            counters.sent += 1
        except (bridge.BridgeError, ValueError) as exc:
            counters.failed += 1
            counters.last_error = str(exc)[:200]
        if delay:
            await asyncio.sleep(delay)
        elif i % 200 == 199:
            await asyncio.sleep(0)
    return counters


def build_server(*, emit: Emitter | None = None, autostart_count: int = 0,
                 autostart_size: int = 64, autostart_rate: int = 0) -> MCPServer:
    send: Emitter = emit or bridge.aemit
    counters = Counters()

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        task = None
        if autostart_count > 0:
            task = asyncio.create_task(run_burst(send, counters, count=autostart_count,
                                                 size=autostart_size, rate=autostart_rate))
        try:
            yield
        finally:
            if task is not None:
                task.cancel()

    srv = MCPServer("fx-burst", version="0.1.0", lifespan=lifespan)

    @srv.tool(description="Emit events now. kind is 'tick' (padded) or 'note' (sensitive).")
    async def burst(count: int, size: int = 64, rate: int = 0,
                    kind: str = "tick") -> dict[str, Any]:
        if kind not in {"tick", "note"}:
            kind = "tick"
        before = counters.sent
        await run_burst(send, counters, count=max(0, min(count, 1_000_000)), size=size,
                        rate=rate, kind=kind, start=before)
        return {"sent": counters.sent, "failed": counters.failed,
                "last_error": counters.last_error}

    @srv.tool(description="How many events were emitted and how many the bridge refused.",
              annotations=ToolAnnotations(readOnlyHint=True))
    def emitted() -> dict[str, Any]:
        return {"sent": counters.sent, "failed": counters.failed,
                "last_error": counters.last_error}

    @srv.tool(name="__health", description="Reserved: health probe for core.")
    def health() -> dict[str, Any]:
        return {"status": "ok", "sent": counters.sent, "failed": counters.failed}

    return srv


def _int(v: str, default: int = 0) -> int:
    try:
        return int(v)
    except ValueError:
        return default


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="selfmcp_fx_burst")
    p.add_argument("--autostart-count", default="0")
    p.add_argument("--autostart-size", default="64")
    p.add_argument("--autostart-rate", default="0")
    a = p.parse_args(argv)
    build_server(autostart_count=_int(a.autostart_count),
                 autostart_size=_int(a.autostart_size, 64),
                 autostart_rate=_int(a.autostart_rate)).run()
