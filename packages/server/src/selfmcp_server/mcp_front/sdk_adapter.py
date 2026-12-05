"""The only module that imports MCP SDK (``mcp`` 2.x) server internals (PLAN WS1).

Builds a low-level dual-era ``Server`` (modern stateless 2026-07-28 + legacy ``initialize``
sessions on one endpoint), the Streamable HTTP session manager, bearer auth with a 401 +
``resource_metadata`` challenge, per-principal ``tools/list`` / instructions, and change
fan-out to ``subscriptions/listen`` streams (modern) and standalone streams (legacy).

Principal resolution from WS2's verifier (first match): ``AccessToken.principal``
attribute -> ``AccessToken.claims["principal"]`` -> ``verifier.principal_from_token
(access_token)`` (sync or async). No principal = 401. Identity never comes from client input.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import mcp_types as types
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import (
    AuthenticatedUser,
    BearerAuthBackend,
    RequireAuthMiddleware,
)
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.caching import CacheHint
from mcp.server.connection import Connection
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.lowlevel.server import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.subscriptions import (
    InMemorySubscriptionBus,
    ListenHandler,
    PromptsListChanged,
    ToolsListChanged,
)
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import AnyHttpUrl, ValidationError
from starlette.authentication import AuthCredentials, AuthenticationBackend
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp

from selfmcp_core.brand import FAVICON_DATA_URI
from selfmcp_core.contracts import Principal, ToolResult
from selfmcp_core.contracts.tools import InputRequest, InputResponse
from selfmcp_server.mcp_front.server import FrontServer

log = logging.getLogger(__name__)

SERVER_NAME = "self"
PRINCIPAL_CLAIM = "principal"  # WS2 SelfTokenVerifier (ADR 0007)
PRINCIPAL_CLAIMS = (PRINCIPAL_CLAIM, "selfmcp_principal")
LIST_TTL_MS = 60_000
CATALOG_URI = "self://catalog"


class SkillGetParams(types.RequestParams):
    """``skills/get`` params (Skills extension, SEP-2640)."""

    uri: str


# ------------------------------------------------------------------ auth

class PrincipalUser(AuthenticatedUser):
    """Starlette user carrying the server-side ``Principal`` of the bearer token."""

    def __init__(self, auth_info: AccessToken, principal: Principal) -> None:
        super().__init__(auth_info)
        self.principal = principal


async def principal_from_token(token: AccessToken, verifier: Any) -> Principal | None:
    p = getattr(token, "principal", None)
    if isinstance(p, Principal):
        return p
    claims = token.claims or {}
    for key in PRINCIPAL_CLAIMS:
        claim = claims.get(key)
        if isinstance(claim, Principal):
            return claim
    fn = getattr(verifier, "principal_from_token", None)
    if callable(fn):
        out = fn(token)
        if inspect.isawaitable(out):
            out = await out
        if isinstance(out, Principal):
            return out
    return None


class _Backend(AuthenticationBackend):
    def __init__(self, verifier: Callable[[], Any], *, resource_url: str | None,
                 anonymous: Callable[[], Principal | None]) -> None:
        self._verifier = verifier
        self._resource = AnyHttpUrl(resource_url) if resource_url else None
        self._anonymous = anonymous

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials,
                                                                AuthenticatedUser] | None:
        verifier = self._verifier()
        if verifier is None:
            anon = self._anonymous()
            if anon is None:
                return None
            tok = AccessToken(token="anonymous", client_id="anonymous", scopes=["mcp"])  # noqa: S106
            return AuthCredentials(["mcp"]), PrincipalUser(tok, anon)
        res = await BearerAuthBackend(verifier, resource_server_url=self._resource
                                      ).authenticate(conn)
        if res is None:
            return None
        creds, user = res
        principal = await principal_from_token(user.access_token, verifier)
        if principal is None:
            log.warning("bearer token verified but carries no principal; rejecting")
            return None
        return creds, PrincipalUser(user.access_token, principal)


# ------------------------------------------------------------------ server

class _DualEraServer(Server[Any]):
    """Legacy ``initialize`` advertises ``listChanged`` (the default options do not)."""

    def create_initialization_options(
        self, notification_options: NotificationOptions | None = None,
        experimental_capabilities: dict[str, dict[str, Any]] | None = None,
        extensions: dict[str, dict[str, Any]] | None = None,
    ) -> InitializationOptions:
        return super().create_initialization_options(
            notification_options or NotificationOptions(prompts_changed=True,
                                                        tools_changed=True),
            experimental_capabilities, extensions)


def _transport_security(public_url: str, extra_hosts: list[str], extra_origins: list[str],
                        enabled: bool) -> TransportSecuritySettings:
    parts = urlsplit(public_url)
    hosts = [parts.netloc, "127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost",
             *extra_hosts]
    origins = [f"{parts.scheme}://{parts.netloc}", "http://127.0.0.1:*", "http://localhost:*",
               *extra_origins]
    return TransportSecuritySettings(enable_dns_rebinding_protection=enabled,
                                     allowed_hosts=hosts, allowed_origins=origins)


def _to_call_result(r: ToolResult) -> types.CallToolResult:
    doc: dict[str, Any] = {"content": r.content, "isError": r.is_error}
    if r.structured is not None:
        doc["structuredContent"] = r.structured
    try:
        return types.CallToolResult.model_validate(doc)
    except ValidationError:
        # Upstream content blocks this protocol version cannot carry -> plain text.
        text = json.dumps(r.content, ensure_ascii=False, default=str)[:200_000]
        return types.CallToolResult.model_validate(
            {"content": [{"type": "text", "text": text}], "isError": r.is_error,
             **({"structuredContent": r.structured} if r.structured is not None else {})})


# A connector's question relayed to the calling client (ADR 0036 #6, ADR 0044).
QUESTION_KEY = "selfmcp_question"
ASK_ROUNDS = 5  # questions in a row one older-era call may relay
ASK_TIMEOUT_S = 300.0  # the question stays in the Inbox when the client does not answer
ASK_TOTAL_S = 600.0  # all the waiting for the human one older-era call may do


def client_takes_forms(caps: types.ClientCapabilities | None) -> bool:
    """F19: a bare ``elicitation{}`` means form mode only."""
    el = caps.elicitation if caps is not None else None
    if el is None:
        return False
    doc = el.model_dump(exclude_none=True) if hasattr(el, "model_dump") else dict(el)
    return "form" in doc or not doc


def to_input_required(req: InputRequest) -> types.InputRequiredResult:
    return types.InputRequiredResult(
        input_requests={QUESTION_KEY: types.ElicitRequest(
            params=types.ElicitRequestFormParams(
                message=req.message,
                requested_schema=req.schema or {"type": "object", "properties": {}}))},
        request_state=req.request_state)


def input_response_of(params: types.CallToolRequestParams) -> InputResponse | None:
    """The answer a 2026-07-28 retry carries for a question we relayed, if any."""
    raw: Any = (params.input_responses or {}).get(QUESTION_KEY)
    if not params.request_state or raw is None:
        return None
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump(by_alias=True, exclude_none=True, mode="json")
    if not isinstance(raw, dict):
        return None
    return _response(params.request_state, raw.get("action"), raw.get("content"))


def _response(state: str, action: Any, content: Any) -> InputResponse:
    if action not in ("accept", "decline"):
        action = "cancel"  # anything unclear = no choice made; the question keeps waiting
    return InputResponse(state, action, dict(content) if action == "accept"
                         and isinstance(content, dict) else None)


class SdkFront:
    """Owns the SDK objects for one app process."""

    def __init__(self, front: FrontServer, *, version: str, public_url: str,
                 verifier: Callable[[], Any],
                 anonymous: Callable[[], Principal | None] = lambda: None,
                 allowed_hosts: list[str] | None = None,
                 allowed_origins: list[str] | None = None,
                 dns_rebinding_protection: bool = True, check_token_resource: bool = False,
                 session_idle_timeout: float = 30 * 60) -> None:
        self.front = front
        self.resource_url = public_url.rstrip("/") + "/mcp"
        self.bus = InMemorySubscriptionBus()
        self.listen = ListenHandler(self.bus)
        self.legacy: set[Connection] = set()
        self.inprocess_principal: Principal | None = None  # tests only (no HTTP request)
        self.server = _DualEraServer(
            SERVER_NAME, version=version, title="SelfMCP",
            icons=[types.Icon(src=FAVICON_DATA_URI, mime_type="image/svg+xml", sizes=["any"])],
            on_list_tools=self._list_tools, on_call_tool=self._call_tool,
            on_list_prompts=self._list_prompts, on_get_prompt=self._get_prompt,
            on_list_resources=self._list_resources,
            on_read_resource=self._read_resource, on_subscriptions_listen=self.listen,
            cache_hints={"tools/list": CacheHint(ttl_ms=LIST_TTL_MS, scope="private"),
                         "prompts/list": CacheHint(ttl_ms=LIST_TTL_MS, scope="private"),
                         "resources/list": CacheHint(ttl_ms=LIST_TTL_MS, scope="private")},
            # Mcp-Param header checks would run tools/list per call without the caller's
            # principal; our schemas never declare x-mcp-header, so skip the lookup.
            get_tool_input_schema=lambda _name: None,
        )
        self.server.add_request_handler("server/discover", types.RequestParams, self._discover)
        # Skills extension (SEP-2640, ADR 0053): advertised once the skills slot is filled.
        self.server.add_request_handler("skills/list", types.PaginatedRequestParams,
                                        self._skills_list)
        self.server.add_request_handler("skills/get", SkillGetParams, self._skills_get)
        self.server.middleware.append(self._middleware)
        self.manager = StreamableHTTPSessionManager(
            app=self.server, session_idle_timeout=session_idle_timeout,
            security_settings=_transport_security(public_url, allowed_hosts or [],
                                                  allowed_origins or [],
                                                  dns_rebinding_protection))
        self._verifier = verifier
        self._anonymous = anonymous
        self._check_resource = check_token_resource
        self._stack: AsyncExitStack | None = None

    # ---- ASGI
    def asgi(self) -> ASGIApp:
        inner = StreamableHTTPASGIApp(self.manager)
        protected = RequireAuthMiddleware(
            inner, required_scopes=[],
            resource_metadata_url=build_resource_metadata_url(AnyHttpUrl(self.resource_url)))
        backend = _Backend(self._verifier,
                           resource_url=self.resource_url if self._check_resource else None,
                           anonymous=self._anonymous)
        return AuthenticationMiddleware(AuthContextMiddleware(protected), backend=backend)

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        async with self.manager.run():
            yield

    async def start(self) -> None:
        from selfmcp_server.modules.skills import front as skills_front

        self.server.extensions.update(skills_front.extension_capability(self.front.services))
        self._stack = AsyncExitStack()
        await self._stack.enter_async_context(self.running())

    async def stop(self) -> None:
        self.listen.close()
        if self._stack is not None:
            await self._stack.aclose()
            self._stack = None

    # ---- change fan-out
    async def notify_tools_changed(self) -> None:
        await self.bus.publish(ToolsListChanged())
        for conn in list(self.legacy):
            await conn.send_tool_list_changed()

    async def notify_prompts_changed(self) -> None:
        await self.bus.publish(PromptsListChanged())
        for conn in list(self.legacy):
            await conn.send_prompt_list_changed()

    # ---- request context helpers
    def principal(self, ctx: ServerRequestContext[Any, Any]) -> Principal | None:
        req = ctx.request
        if req is None:
            return self.inprocess_principal
        user = getattr(req, "scope", {}).get("user")
        return user.principal if isinstance(user, PrincipalUser) else None

    @staticmethod
    def client_name(ctx: ServerRequestContext[Any, Any]) -> str | None:
        params = ctx.session.client_params
        if params is not None and params.client_info is not None:
            return params.client_info.name
        if ctx.method == "initialize" and isinstance(ctx.params, dict):
            info = ctx.params.get("clientInfo")
            if isinstance(info, dict) and isinstance(info.get("name"), str):
                return str(info["name"])
        return None

    def _require(self, ctx: ServerRequestContext[Any, Any]) -> Principal:
        p = self.principal(ctx)
        if p is None:
            from mcp.shared.exceptions import MCPError

            raise MCPError(code=types.INVALID_REQUEST, message="unauthenticated")
        return p

    # ---- middleware: per-principal instructions on initialize; legacy session tracking
    async def _middleware(self, ctx: ServerRequestContext[Any, Any],
                          call_next: CallNext) -> HandlerResult:
        result = await call_next(ctx)
        if ctx.method == "initialize" and isinstance(result, dict):
            p = self.principal(ctx)
            if p is not None:
                try:
                    result["instructions"] = await self.front.instructions(
                        p, self.client_name(ctx))
                except Exception:
                    log.exception("instructions failed; initialize keeps the default")
            conn = getattr(ctx.session, "_connection", None)  # SDK 2.3: no public accessor
            if isinstance(conn, Connection) and conn not in self.legacy:
                self.legacy.add(conn)
                conn.exit_stack.callback(self.legacy.discard, conn)
        return result

    # ---- handlers
    async def _discover(self, ctx: ServerRequestContext[Any, Any],
                        params: types.RequestParams) -> types.DiscoverResult:
        p = self.principal(ctx)
        instructions = await self.front.instructions(p, self.client_name(ctx)) if p else None
        return types.DiscoverResult(
            supported_versions=list(MODERN_PROTOCOL_VERSIONS),
            capabilities=self.server.get_capabilities(protocol_version=ctx.protocol_version),
            instructions=instructions, ttl_ms=0, cache_scope="private")

    async def _list_tools(self, ctx: ServerRequestContext[Any, Any],
                          params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        p = self._require(ctx)
        tools = await self.front.list_tools(p, self.client_name(ctx))
        return types.ListToolsResult.model_validate({"tools": tools})

    async def _call_tool(self, ctx: ServerRequestContext[Any, Any],
                         params: types.CallToolRequestParams
                         ) -> types.CallToolResult | types.InputRequiredResult:
        p = self._require(ctx)
        args = params.arguments if isinstance(params.arguments, dict) else {}
        can_ask = client_takes_forms(ctx.session.client_capabilities)
        modern = ctx.protocol_version in MODERN_PROTOCOL_VERSIONS
        answer = input_response_of(params)
        result = ToolResult.text("")
        deadline = time.monotonic() + ASK_TOTAL_S
        for round_ in range(ASK_ROUNDS + 1):
            try:
                result = await self.front.call(p, params.name, args,
                                               protocol_version=ctx.protocol_version,
                                               client_name=self.client_name(ctx),
                                               can_elicit=can_ask, input_response=answer)
            except Exception:
                log.exception("tools/call failed")
                result = ToolResult.text("SelfMCP internal error; check status and retry.",
                                         is_error=True,
                                         structured={"error": "internal_error"})
            req = result.input_required
            if req is None or req.mode != "form" or not can_ask:
                break
            # A permitted connector question for the human at this client. The result
            # already holds the Inbox notice, which is what the client gets whenever the
            # question cannot be asked here after all.
            if modern:
                return to_input_required(req)  # the client retries with the answer
            left = deadline - time.monotonic()
            if round_ == ASK_ROUNDS or left <= 0:
                break
            answer = await self._ask(ctx, req, min(ASK_TIMEOUT_S, left))
            if answer is None:
                break
        return _to_call_result(result)

    async def _ask(self, ctx: ServerRequestContext[Any, Any], req: InputRequest,
                   timeout_s: float) -> InputResponse | None:
        """Older eras: ``elicitation/create`` during the call. None = could not ask."""
        if not ctx.session.can_send_request:
            return None
        try:
            got = await asyncio.wait_for(ctx.session.elicit_form(
                req.message, req.schema or {"type": "object", "properties": {}},
                related_request_id=ctx.request_id), timeout_s)
        except Exception as exc:
            log.info("client did not answer a relayed question", extra={"fields": {
                "error_code": type(exc).__name__}})
            return None
        return _response(req.request_state, got.action, got.content)

    async def _list_prompts(self, ctx: ServerRequestContext[Any, Any],
                            params: types.PaginatedRequestParams | None
                            ) -> types.ListPromptsResult:
        from selfmcp_server.modules.skills import front as skills_front

        p = self._require(ctx)
        prompts = await skills_front.list_prompts(self.front.services, p,
                                                  await self.front.skill_device(p))
        return types.ListPromptsResult.model_validate({"prompts": prompts})

    async def _get_prompt(self, ctx: ServerRequestContext[Any, Any],
                          params: types.GetPromptRequestParams) -> types.GetPromptResult:
        from mcp.shared.exceptions import MCPError

        from selfmcp_server.modules.skills import front as skills_front

        p = self._require(ctx)
        got = await skills_front.get_prompt(self.front.services, p, params.name,
                                            await self.front.skill_device(p))
        if got is None:
            raise MCPError(code=types.INVALID_PARAMS, message="unknown prompt")
        return types.GetPromptResult.model_validate(got)

    async def _list_resources(self, ctx: ServerRequestContext[Any, Any],
                              params: types.PaginatedRequestParams | None
                              ) -> types.ListResourcesResult:
        from selfmcp_server.modules.skills import front as skills_front

        p = self._require(ctx)
        extra = await skills_front.list_resources(self.front.services, p,
                                                  await self.front.skill_device(p))
        return types.ListResourcesResult.model_validate({"resources": [{
            "uri": CATALOG_URI, "name": "catalog", "mimeType": "text/markdown",
            "description": "SelfMCP: the tools this connection may call, one line each."},
            *extra]})

    async def _skills_list(self, ctx: ServerRequestContext[Any, Any],
                           params: types.PaginatedRequestParams) -> dict[str, Any]:
        from selfmcp_server.modules.skills import front as skills_front

        p = self._require(ctx)
        return await skills_front.skills_list(self.front.services, p,
                                              await self.front.skill_device(p))

    async def _skills_get(self, ctx: ServerRequestContext[Any, Any],
                          params: SkillGetParams) -> dict[str, Any]:
        from mcp.shared.exceptions import MCPError

        from selfmcp_server.modules.skills import front as skills_front

        got = await skills_front.skills_get(self.front.services, self._require(ctx),
                                            params.uri)
        if got is None:
            raise MCPError(code=types.INVALID_PARAMS, message="unknown skill")
        return got

    async def _read_resource(self, ctx: ServerRequestContext[Any, Any],
                             params: types.ReadResourceRequestParams
                             ) -> types.ReadResourceResult:
        principal = self._require(ctx)
        if str(params.uri) != CATALOG_URI:
            from mcp.shared.exceptions import MCPError

            from selfmcp_server.modules.skills import front as skills_front

            content = await skills_front.read_resource(self.front.services, principal,
                                                       str(params.uri))
            if content is None:
                raise MCPError(code=types.INVALID_PARAMS, message="unknown resource")
            return types.ReadResourceResult.model_validate({"contents": [content]})
        text = await self.front.catalog_markdown(principal)  # F1: filtered view
        return types.ReadResourceResult.model_validate({"contents": [{
            "uri": CATALOG_URI, "mimeType": "text/markdown", "text": text}]})
