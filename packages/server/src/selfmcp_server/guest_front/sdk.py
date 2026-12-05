"""MCP SDK wiring for the guest endpoint (the only guest_front module importing the SDK).

One low-level dual-era server (modern stateless + legacy ``initialize`` sessions) and one
Streamable HTTP session manager for every link. The gate authenticates each HTTP request
and puts a ``GuestRequest`` in the ASGI scope; handlers read it from there on every request,
so a session started through one link can never act through another (the path decides).
No prompts, resources or skills on the guest surface.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import mcp_types as types
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.lowlevel.server import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from starlette.types import ASGIApp

from selfmcp_core.contracts import ToolResult
from selfmcp_server.guest_front.server import GuestFrontServer, GuestRequest
from selfmcp_server.mcp_front.sdk_adapter import _to_call_result, _transport_security

log = logging.getLogger(__name__)

SCOPE_KEY = "selfmcp.guest"
SERVER_NAME = "self-space"


class _GuestServer(Server[Any]):
    def create_initialization_options(
        self, notification_options: NotificationOptions | None = None,
        experimental_capabilities: dict[str, dict[str, Any]] | None = None,
        extensions: dict[str, dict[str, Any]] | None = None,
    ) -> InitializationOptions:
        return super().create_initialization_options(
            notification_options or NotificationOptions(tools_changed=False),
            experimental_capabilities, extensions)


def guest_of(ctx: ServerRequestContext[Any, Any]) -> GuestRequest | None:
    req = ctx.request
    scope = getattr(req, "scope", None)
    got = scope.get(SCOPE_KEY) if isinstance(scope, dict) else None
    return got if isinstance(got, GuestRequest) else None


class GuestSdk:
    def __init__(self, front: GuestFrontServer, *, version: str, public_url: str,
                 allowed_hosts: list[str] | None = None,
                 allowed_origins: list[str] | None = None,
                 dns_rebinding_protection: bool = True,
                 session_idle_timeout: float = 30 * 60) -> None:
        self.front = front
        self.server = _GuestServer(SERVER_NAME, version=version, title="SelfMCP shared space",
                                   on_list_tools=self._list_tools,
                                   on_call_tool=self._call_tool,
                                   get_tool_input_schema=lambda _name: None)
        self.server.add_request_handler("server/discover", types.RequestParams, self._discover)
        self.server.middleware.append(self._middleware)
        self.manager = StreamableHTTPSessionManager(
            app=self.server, session_idle_timeout=session_idle_timeout,
            security_settings=_transport_security(public_url, allowed_hosts or [],
                                                  allowed_origins or [],
                                                  dns_rebinding_protection))
        self._stack: AsyncExitStack | None = None

    def asgi(self) -> ASGIApp:
        return StreamableHTTPASGIApp(self.manager)

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        async with self.manager.run():
            yield

    async def start(self) -> None:
        self._stack = AsyncExitStack()
        await self._stack.enter_async_context(self.running())

    async def stop(self) -> None:
        if self._stack is not None:
            await self._stack.aclose()
            self._stack = None

    @staticmethod
    def _require(ctx: ServerRequestContext[Any, Any]) -> GuestRequest:
        gr = guest_of(ctx)
        if gr is None:
            from mcp.shared.exceptions import MCPError

            raise MCPError(code=types.INVALID_REQUEST, message="unauthenticated")
        return gr

    async def _middleware(self, ctx: ServerRequestContext[Any, Any],
                          call_next: CallNext) -> HandlerResult:
        result = await call_next(ctx)
        if ctx.method == "initialize" and isinstance(result, dict):
            gr = guest_of(ctx)
            if gr is not None:
                try:
                    result["instructions"] = await self.front.instructions(gr)
                except Exception:
                    log.exception("guest instructions failed")
        return result

    async def _discover(self, ctx: ServerRequestContext[Any, Any],
                        params: types.RequestParams) -> types.DiscoverResult:
        gr = guest_of(ctx)
        return types.DiscoverResult(
            supported_versions=list(MODERN_PROTOCOL_VERSIONS),
            capabilities=self.server.get_capabilities(protocol_version=ctx.protocol_version),
            instructions=await self.front.instructions(gr) if gr else None, ttl_ms=0,
            cache_scope="private")

    async def _list_tools(self, ctx: ServerRequestContext[Any, Any],
                          params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        gr = self._require(ctx)
        return types.ListToolsResult.model_validate({"tools": await self.front.list_tools(gr)})

    async def _call_tool(self, ctx: ServerRequestContext[Any, Any],
                         params: types.CallToolRequestParams) -> types.CallToolResult:
        gr = self._require(ctx)
        args = params.arguments if isinstance(params.arguments, dict) else {}
        try:
            result = await self.front.call(gr, params.name, args,
                                           protocol_version=ctx.protocol_version)
        except Exception:
            log.exception("guest tools/call failed")
            result = ToolResult.text("SelfMCP internal error; try again later.",
                                     is_error=True, structured={"error": "internal_error"})
        return _to_call_result(result)
