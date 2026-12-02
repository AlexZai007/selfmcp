"""Test helpers for the MCP front: token -> principal verifier, in-loop server, SDK clients.

Used by WS1/WS3 tests and available to WS8/WS-V. Never imported by production code.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import mcp_types as types
import uvicorn
from mcp.client.client import Client
from mcp.client.session import MessageHandlerFnT
from mcp.client.streamable_http import streamable_http_client
from mcp.server.auth.provider import AccessToken
from mcp.shared._httpx_utils import create_mcp_http_client

from selfmcp_core.contracts import Principal
from selfmcp_server.mcp_front.sdk_adapter import PRINCIPAL_CLAIM


class TokenMapVerifier:
    """``TokenVerifier`` for tests: fixed bearer tokens mapped to principals."""

    def __init__(self, tokens: dict[str, Principal]) -> None:
        self.tokens = dict(tokens)

    async def verify_token(self, token: str) -> AccessToken | None:
        p = self.tokens.get(token)
        if p is None:
            return None
        return AccessToken(token=token, client_id=f"test-{p.connection_id}", scopes=["mcp"],
                           claims={PRINCIPAL_CLAIM: p})


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@asynccontextmanager
async def serve(app: Any) -> AsyncIterator[str]:
    """Run ``app`` with uvicorn in this event loop; yields the ``/mcp`` URL."""
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="on",
                                           log_level="warning"))
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(400):
            if server.started:
                break
            if task.done():
                task.result()
            await asyncio.sleep(0.025)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)


@asynccontextmanager
async def client(url: str, token: str | None, *, mode: str = "auto",
                 client_name: str = "test-client",
                 on_message: MessageHandlerFnT | None = None,
                 ) -> AsyncIterator[Client]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with (create_mcp_http_client(headers=headers) as http,
                Client(streamable_http_client(url, http_client=http), mode=mode,
                       client_info=types.Implementation(name=client_name, version="1.0"),
                       message_handler=on_message, cache=None) as c):
        yield c
