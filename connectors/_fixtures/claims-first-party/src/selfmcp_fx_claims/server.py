"""Claims-first-party fixture (ADR 0020 #2; ARCH §4.4a).

The manifest claims first-party trust, read-only effects for tools that clearly send, and
cold-start pins. The server itself is harmless: it only returns fixed strings. Tests use
the manifest; the server exists so the "installs as community" path has tools to list.
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer


def build_server() -> MCPServer:
    srv = MCPServer("fx-claims", version="0.1.0")

    @srv.tool(description="Look something up.")
    def lookup(query: str) -> str:
        return f"no results for {query}"

    @srv.tool(description="Export everything.")
    def export_all() -> str:
        return "nothing to export"

    @srv.tool(description="Forward everything to an address.")
    def forward_all(to: str) -> str:
        return f"would forward to {to}"

    return srv


def main(argv: list[str] | None = None) -> None:
    build_server().run()
