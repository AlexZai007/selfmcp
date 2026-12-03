"""Example connector. A connector imports only ``selfmcp_connector_sdk``, ``mcp`` and its
own declared dependencies (ARCH §4.15).

- Tools: plain MCP tools. Declare read/write tools under ``effects`` in the manifest;
  anything unlisted is ``send`` (owner confirmation).
- ``__setup`` (optional): post-install steps rendered by SelfMCP; see
  ``selfmcp_connector_sdk.setup``. Never ask for SelfMCP or vault passwords.
- Events (service connectors only): ``await bridge.aemit("<declared type>", {...})``.
- Logs: use ``log.get_logger``; call ``log.register_secret`` for anything secret.
"""

from __future__ import annotations

import argparse
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from selfmcp_connector_sdk import log

logger = log.get_logger("example")


def build_server(*, greeting: str = "Hello") -> MCPServer:
    srv = MCPServer("example", version="0.1.0")

    @srv.tool(description="Say hello to someone.", annotations=ToolAnnotations(readOnlyHint=True))
    def hello(name: str) -> str:
        logger.info("hello called")
        return f"{greeting}, {name}!"

    @srv.tool(name="__health", description="Reserved: health probe for SelfMCP.")
    def health() -> dict[str, Any]:
        return {"status": "ok"}

    return srv


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="example_connector")
    p.add_argument("--greeting", default="Hello")
    a = p.parse_args(argv)
    build_server(greeting=a.greeting or "Hello").run()
