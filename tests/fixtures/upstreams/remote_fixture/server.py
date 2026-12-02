"""Minimal remote MCP upstream for gateway tests (PLAN M1 WS4).

Streamable HTTP, dual-era (modern ``server/discover`` and legacy ``initialize``).
Tools: echo, add, slow(seconds), send_message (no annotations -> send), fail,
big_result(kb), whoami (echoes the Authorization header back, to prove scrubbing),
toggle_extra (adds/removes tool ``extra`` and notifies ``tools/list_changed``).
Route ``/broken`` answers every request with an error echoing the Authorization header.
``legacy_only=True`` answers ``server/discover`` with "method not found" (so clients fall
back to the ``initialize`` handshake) and sends ``tools/list_changed`` to every legacy
session, the way a pre-2026 server does.

Run standalone::

    uv run python tests/fixtures/upstreams/remote_fixture/server.py --port 9100

In tests use ``serve_in_thread()``; it returns the MCP URL and a stop function.
"""

from __future__ import annotations

import argparse
import asyncio
import socket
import threading
import time
from collections.abc import Callable
from typing import Any

import mcp_types
import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

READ_ONLY = ToolAnnotations(readOnlyHint=True)
# Every executed send_message, so tests can prove a draft was NOT executed.
SENT: list[dict[str, str]] = []


def build_server(*, legacy_only: bool = False) -> MCPServer:
    srv = MCPServer("remote-fixture", version="1.0.0",
                    instructions="Test upstream for SelfMCP gateway tests.")
    legacy_sessions: list[Any] = []  # sessions that finished the initialize handshake

    @srv.tool(description="Echo the text back.", annotations=READ_ONLY)
    def echo(text: str) -> str:
        return text

    @srv.tool(description="Add two integers.", annotations=READ_ONLY)
    def add(a: int, b: int) -> int:
        return a + b

    @srv.tool(description="Sleep for the given number of seconds, then report.",
              annotations=READ_ONLY)
    async def slow(seconds: float) -> str:
        await asyncio.sleep(seconds)
        return f"slept {seconds}s"

    @srv.tool(description="Send a message to a recipient.")  # no annotations -> send
    def send_message(to: str, text: str) -> str:
        SENT.append({"to": to, "text": text})
        return f"sent to {to}: {text}"

    @srv.tool(description="Always fails with the given message.", annotations=READ_ONLY)
    def fail(message: str = "boom") -> str:
        raise ToolError(message)

    @srv.tool(description="Return a text result of the given size in KiB.",
              annotations=READ_ONLY)
    def big_result(kb: int = 300) -> str:
        return "x" * (kb * 1024)

    @srv.tool(description="Return the Authorization header and the given value.",
              annotations=READ_ONLY)
    def whoami(ctx: Context, value: str = "") -> str:
        request = ctx.request_context.request
        headers = getattr(request, "headers", None) or {}
        auth = headers.get("authorization", "")
        return f"auth={auth} value={value}"

    @srv.tool(description="Add or remove the tool 'extra' and notify list_changed.",
              annotations=READ_ONLY)
    async def toggle_extra(ctx: Context) -> str:
        names = {t.name for t in await srv.list_tools()}
        if "extra" in names:
            srv.remove_tool("extra")
            state = "removed"
        else:
            srv.add_tool(_extra, name="extra", description="Extra tool added at runtime.",
                         annotations=READ_ONLY)
            state = "added"
        await ctx.notify_tools_changed()  # modern: subscriptions/listen streams
        for session in list(legacy_sessions):  # legacy: a notification on each session
            try:
                await session.send_tool_list_changed()
            except Exception:
                legacy_sessions.remove(session)
        return state

    @srv.custom_route("/broken", methods=["POST", "GET", "DELETE"])  # type: ignore[untyped-decorator]
    async def broken(request: Request) -> Response:
        """A misbehaving upstream: every JSON-RPC request fails with an error message that
        leaks the Authorization header, to prove the gateway scrubs ``last_error``."""
        try:
            req_id = (await request.json()).get("id")
        except Exception:
            req_id = None
        msg = f"rejected credentials {request.headers.get('authorization', '')}"
        return JSONResponse({"jsonrpc": "2.0", "id": req_id,
                             "error": {"code": -32001, "message": msg}})

    if legacy_only:
        low = srv._lowlevel_server

        async def no_discover(ctx: Any, params: Any) -> Any:
            raise MCPError(mcp_types.METHOD_NOT_FOUND, "Method not found")

        async def on_initialized(ctx: Any, params: Any) -> None:
            legacy_sessions.append(ctx.session)

        low.add_request_handler("server/discover", mcp_types.RequestParams, no_discover)
        low.add_notification_handler("notifications/initialized",
                                     mcp_types.NotificationParams, on_initialized)
    return srv


def _extra() -> str:
    return "extra"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def serve_in_thread(port: int | None = None, *, legacy_only: bool = False,
                    ) -> tuple[str, Callable[[], None], MCPServer]:
    """Start the fixture on 127.0.0.1 in a daemon thread. Returns (url, stop, server)."""
    port = port or free_port()
    srv = build_server(legacy_only=legacy_only)
    app = srv.streamable_http_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                            lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("remote fixture did not start")
        time.sleep(0.02)

    def stop() -> None:
        server.should_exit = True
        thread.join(timeout=10)

    return f"http://127.0.0.1:{port}/mcp", stop, srv


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9100)
    p.add_argument("--legacy-only", action="store_true",
                   help="pre-2026 server: initialize handshake only")
    a: Any = p.parse_args(argv)
    uvicorn.run(build_server(legacy_only=a.legacy_only).streamable_http_app(), host=a.host,
                port=a.port)


if __name__ == "__main__":
    main()
