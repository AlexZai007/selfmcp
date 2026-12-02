"""Context tax: what a client loads before the first user turn (tools/list + instructions).

Measured with the SDK client against the same endpoints the model uses. Token counts are an
estimate (UTF-8 chars / 4); per-run first-turn input tokens from transcripts are reported
next to it as the client-side truth.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from selfmcp_eval.runners.base import McpServer

CHARS_PER_TOKEN = 4


@dataclass
class ContextTax:
    servers: int
    tools: int
    tools_chars: int
    instructions_chars: int
    error: str | None = None

    @property
    def est_tokens(self) -> int:
        return (self.tools_chars + self.instructions_chars) // CHARS_PER_TOKEN


async def _measure_one(server: McpServer) -> tuple[int, int, int]:
    async with httpx2.AsyncClient(headers=server.headers, timeout=30) as http:
        transport = streamable_http_client(server.url, http_client=http)
        async with Client(transport, cache=None) as client:  # type: ignore[arg-type]
            result = await client.list_tools()
            tools = [t.model_dump(by_alias=True, exclude_none=True) for t in result.tools]
            instructions = client.instructions or ""
    return len(tools), len(json.dumps(tools, ensure_ascii=False)), len(instructions)


async def measure(servers: list[McpServer]) -> ContextTax:
    tax = ContextTax(servers=len(servers), tools=0, tools_chars=0, instructions_chars=0)
    try:
        for s in servers:
            n, tchars, ichars = await _measure_one(s)
            tax.tools += n
            tax.tools_chars += tchars
            tax.instructions_chars += ichars
    except Exception as exc:  # report, never fail the run on a measurement
        tax.error = f"{type(exc).__name__}: {exc}"[:300]
    return tax
