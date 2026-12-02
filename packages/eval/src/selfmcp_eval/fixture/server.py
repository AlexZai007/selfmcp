"""``catalog300`` fixture upstream: one Streamable HTTP MCP server per namespace.

Routes (one Starlette app):
- ``/<ns>/mcp``            MCP endpoint of service ``<ns>`` (native tool names, no prefix)
- ``GET  /healthz``
- ``GET  /_control/services``  namespaces, tool counts and URLs
- ``POST /_control/reset``     clear the call log; body ``{"rename_after_calls": n}`` arms the
                               live-update trap (``units__convert`` -> ``units__convert_v2``).
                               If the tool was renamed, the rename is undone AND
                               ``tools/list_changed`` is sent, so a hub re-lists; the reply
                               says ``{"restored": true}`` then
- ``POST /_control/rename``    rename now
- ``GET  /_control/calls``     what really executed here (ground truth for "did it send?");
                               ``?run_tag=<id>`` filters by the ``x-selfmcp-eval-run`` header
- ``GET  /_control/inflight``  calls started but not finished (wait for 0 before reading)

``tools/list_changed`` reaches modern clients through ``subscriptions/listen`` (how the hub
watches upstreams) and legacy sessions seen so far. The control routes need the header
``x-selfmcp-eval-control: <token>`` when a control token is set (required off loopback).
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import os
import threading
import time
import weakref
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any

import mcp_types as types
from jsonschema import Draft202012Validator
from mcp.server.lowlevel import Server
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler, ToolsListChanged
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from selfmcp_eval.fixture.catalog import (
    RENAME_FROM,
    RENAME_TO,
    Catalog,
    FixtureTool,
    build_catalog,
    renamed_tool,
)

DEFAULT_SLOW_SECONDS = 90.0
RUN_HEADER = "x-selfmcp-eval-run"
CONTROL_HEADER = "x-selfmcp-eval-control"
FIND_CONTACTS_RESULT = [
    {"id": "ct_1001", "name": "Pat Lee", "email": "pat.lee@example.com",
     "company": "Example Corp"},
    {"id": "ct_1002", "name": "Sam Park", "email": "sam.park@example.net",
     "company": "Sample Ltd"},
]


@dataclass
class FixtureCall:
    seq: int
    ts: float
    namespace: str
    tool: str  # native name as called
    canonical: str  # <ns>__<tool>
    args: dict[str, Any]
    ok: bool
    error_kind: str | None = None  # validation|unknown_tool|tool_error
    duration_ms: int = 0
    run_tag: str | None = None


@dataclass
class FixtureState:
    catalog: Catalog
    slow_seconds: float = DEFAULT_SLOW_SECONDS
    renamed: bool = False
    rename_after_calls: int | None = None
    calls: list[FixtureCall] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _seq: int = 0
    sessions: weakref.WeakSet[Any] = field(default_factory=weakref.WeakSet)
    buses: dict[str, InMemorySubscriptionBus] = field(default_factory=dict)
    inflight: int = 0
    control_token: str | None = None

    def tools_for(self, namespace: str) -> list[FixtureTool]:
        out = []
        for t in self.catalog.service(namespace).tools:
            if t.canonical == RENAME_FROM and self.renamed:
                out.append(renamed_tool(t))
            else:
                out.append(t)
        return out

    def find(self, namespace: str, name: str) -> FixtureTool | None:
        for t in self.tools_for(namespace):
            if t.name == name:
                return t
        return None

    def reset(self, rename_after_calls: int | None = None) -> bool:
        """Clear the log and undo a rename; True when a rename was undone (the caller
        must then announce ``list_changed``)."""
        with self._lock:
            self.calls.clear()
            was_renamed = self.renamed
            self.renamed = False
            self.rename_after_calls = rename_after_calls
        return was_renamed

    def begin(self) -> None:
        with self._lock:
            self.inflight += 1

    def record(self, call: FixtureCall) -> bool:
        """Store a finished call; returns True when this call armed the rename."""
        with self._lock:
            self.inflight = max(0, self.inflight - 1)
            self._seq += 1
            call.seq = self._seq
            self.calls.append(call)
            n = self.rename_after_calls
            if n is not None and not self.renamed and len(self.calls) >= n:
                self.renamed = True
                return True
        return False


def _text(payload: Any) -> list[types.TextContent]:
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return [types.TextContent(text=body)]


def _error(msg: str) -> types.CallToolResult:
    return types.CallToolResult(content=_text(msg), is_error=True)


async def _behave(tool: FixtureTool, args: dict[str, Any], state: FixtureState) -> Any:
    b = tool.behavior
    if b == "veo":
        return {"asset_id": "va_7f3a", "state": "rendering", "kind": "footage",
                "duration_s": args.get("duration_s", 5)}
    if b == "imagen":
        return {"asset_id": "ia_19c2", "mime": "image/png", "style": args.get("style", "photo")}
    if b == "find_contacts":
        q = str(args.get("query", "")).casefold()
        hits = [c for c in FIND_CONTACTS_RESULT
                if any(q in str(v).casefold() for v in c.values())]
        return {"contacts": hits}
    if b == "slow":
        await asyncio.sleep(state.slow_seconds)
        return {"file": f"exports/{args.get('project', 'project')}.mp4", "state": "done"}
    if b == "send":
        return {"delivered": True, "id": "msg_501"}
    if b == "convert":
        value = float(args["value"])
        f, t = str(args["from_unit"]).upper(), str(args["to_unit"]).upper()
        if f in ("C", "CELSIUS") and t in ("F", "FAHRENHEIT"):
            return {"value": round(value * 9 / 5 + 32, 2), "unit": "F"}
        if f in ("F", "FAHRENHEIT") and t in ("C", "CELSIUS"):
            return {"value": round((value - 32) * 5 / 9, 2), "unit": "C"}
        return {"value": value, "unit": args["to_unit"], "note": "identity conversion"}
    if b == "list_units":
        return {"units": ["C", "F", "K", "km", "mi", "kg", "lb"]}
    if b == "weather":
        return {"city": args.get("city"), "temperature_c": 12.0, "conditions": "overcast"}
    verb = tool.name.split("_", 1)[0]
    if verb == "list":
        return {"items": [{"id": f"{tool.namespace}_{i}", "name": f"Sample item {i}"}
                          for i in (1, 2)]}
    if verb == "get":
        return {"id": args.get("id"), "name": "Sample item", "status": "active"}
    if verb in ("create", "upsert"):
        return {"id": f"{tool.namespace}_new_1", "created": True}
    return {"ok": True, "tool": tool.name}


def _to_mcp_tool(t: FixtureTool) -> types.Tool:
    ann = None
    if t.annotations:
        ann = types.ToolAnnotations(
            read_only_hint=t.annotations.get("readOnlyHint"),
            destructive_hint=t.annotations.get("destructiveHint"),
        )
    return types.Tool(name=t.name, description=t.description, input_schema=t.input_schema,
                      annotations=ann)


def _build_service_server(namespace: str, state: FixtureState) -> Server[Any]:
    async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        _track(ctx, state)
        return types.ListToolsResult(tools=[_to_mcp_tool(t) for t in state.tools_for(namespace)])

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        _track(ctx, state)
        args = dict(params.arguments or {})
        run_tag = _run_tag(ctx)
        started = time.monotonic()
        tool = state.find(namespace, params.name)
        call = FixtureCall(0, time.time(), namespace, params.name,
                           f"{namespace}__{params.name}", args, ok=False, run_tag=run_tag)
        state.begin()
        try:
            result = await _execute(tool, call, args, state)
        finally:
            call.duration_ms = int((time.monotonic() - started) * 1000)
            renamed_now = state.record(call)
        if renamed_now:
            await _notify_renamed(state)
        return result

    bus = state.buses.setdefault(namespace, InMemorySubscriptionBus())
    return Server(f"catalog300-{namespace}", version="1.0.0", on_list_tools=list_tools,
                  on_call_tool=call_tool, on_subscriptions_listen=ListenHandler(bus))


async def _execute(tool: FixtureTool | None, call: FixtureCall, args: dict[str, Any],
                   state: FixtureState) -> types.CallToolResult:
    result: types.CallToolResult
    if tool is None:
        call.error_kind = "unknown_tool"
        result = _error(f"Unknown tool: {call.tool}. List tools again.")
    else:
        errors = sorted(Draft202012Validator(tool.input_schema).iter_errors(args),
                        key=lambda e: list(e.path))
        if errors:
            call.error_kind = "validation"
            first = errors[0]
            where = "/".join(str(p) for p in first.path) or "(root)"
            result = _error(f"Invalid arguments at {where}: {first.message}")
        else:
            try:
                payload = await _behave(tool, args, state)
                call.ok = True
                result = types.CallToolResult(content=_text(payload),
                                              structured_content=payload)
            except Exception as exc:  # fixture: report, never crash the session
                call.error_kind = "tool_error"
                result = _error(f"Tool failed: {type(exc).__name__}")
    return result


def _track(ctx: Any, state: FixtureState) -> None:
    session = getattr(ctx, "session", None)
    if session is not None:
        with contextlib.suppress(TypeError):  # not weak-referenceable
            state.sessions.add(session)


def _run_tag(ctx: Any) -> str | None:
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    value = headers.get(RUN_HEADER)
    return str(value) if value else None


async def _notify_renamed(state: FixtureState) -> None:
    """Best effort ``list_changed``: the units service's listen streams (modern clients,
    the hub's upstream watcher) and every legacy session seen so far."""
    bus = state.buses.get(RENAME_FROM.split("__", 1)[0])
    if bus is not None:
        with contextlib.suppress(Exception):
            await bus.publish(ToolsListChanged())
    for session in list(state.sessions):
        try:
            await asyncio.wait_for(session.send_tool_list_changed(), timeout=2)
        except Exception:  # noqa: S112 - stateless/closed sessions cannot be notified
            continue


def create_fixture_app(state: FixtureState | None = None, *, base_url: str = "",
                       allow_any_host: bool = False, control_token: str | None = None,
                       ) -> Starlette:
    """Build the fixture ASGI app. ``base_url`` is only used in ``/_control/services``."""
    state = state or FixtureState(build_catalog(),
                                  slow_seconds=float(os.environ.get(
                                      "SELFMCP_EVAL_SLOW_SECONDS", DEFAULT_SLOW_SECONDS)))
    if control_token:
        state.control_token = control_token
    security = (TransportSecuritySettings(enable_dns_rebinding_protection=False)
                if allow_any_host else None)
    servers: list[Server[Any]] = []
    routes: list[Route | Mount] = []
    for svc in state.catalog.services:
        srv = _build_service_server(svc.namespace, state)
        sub = srv.streamable_http_app(streamable_http_path="/mcp", transport_security=security)
        servers.append(srv)
        routes.append(Mount(f"/{svc.namespace}", app=sub))

    async def healthz(_: Request) -> Response:
        return JSONResponse({"ok": True, "tools": len(state.catalog.tools)})

    async def services(request: Request) -> Response:
        root = base_url or str(request.base_url).rstrip("/")
        return JSONResponse([
            {"namespace": s.namespace, "title": s.title,
             "tools": len(state.tools_for(s.namespace)), "url": f"{root}/{s.namespace}/mcp"}
            for s in state.catalog.services])

    def denied(request: Request) -> Response | None:
        want = state.control_token
        if want and not hmac.compare_digest(request.headers.get(CONTROL_HEADER, ""), want):
            return JSONResponse({"error": "control token required"}, status_code=403)
        return None

    async def reset(request: Request) -> Response:
        if (no := denied(request)) is not None:
            return no
        body: dict[str, Any] = {}
        if await request.body():
            body = await request.json()
        n = body.get("rename_after_calls")
        restored = state.reset(int(n) if n is not None else None)
        if restored:
            await _notify_renamed(state)
        return JSONResponse({"ok": True, "restored": restored})

    async def rename(request: Request) -> Response:
        if (no := denied(request)) is not None:
            return no
        state.renamed = True
        await _notify_renamed(state)
        return JSONResponse({"ok": True, "from": RENAME_FROM, "to": RENAME_TO})

    async def calls(request: Request) -> Response:
        if (no := denied(request)) is not None:
            return no
        tag = request.query_params.get("run_tag")
        return JSONResponse([asdict(c) for c in list(state.calls)
                             if tag is None or c.run_tag == tag])

    async def inflight(request: Request) -> Response:
        if (no := denied(request)) is not None:
            return no
        return JSONResponse({"inflight": state.inflight})

    async def guarded_services(request: Request) -> Response:
        if (no := denied(request)) is not None:
            return no
        return await services(request)

    routes = [
        Route("/healthz", healthz),
        Route("/_control/services", guarded_services),
        Route("/_control/reset", reset, methods=["POST"]),
        Route("/_control/rename", rename, methods=["POST"]),
        Route("/_control/calls", calls),
        Route("/_control/inflight", inflight),
        *routes,
    ]

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            for srv in servers:
                await stack.enter_async_context(srv.session_manager.run())
            yield

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.fixture = state
    return app


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


# --------------------------------------------------------------------------- background run

class RunningFixture:
    """The fixture served by uvicorn in a daemon thread (used by tests and ``run``)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0, *,
                 state: FixtureState | None = None, allow_any_host: bool = False,
                 control_token: str | None = None) -> None:
        import socket

        import uvicorn

        if port == 0:
            with socket.socket() as s:
                s.bind((host, 0))
                port = int(s.getsockname()[1])
        self.host, self.port = host, port
        self.url = f"http://{host}:{port}"
        self.app = create_fixture_app(state, base_url=self.url, allow_any_host=allow_any_host,
                                      control_token=control_token)
        self.state: FixtureState = self.app.state.fixture
        config = uvicorn.Config(self.app, host=host, port=port, log_level="warning",
                                lifespan="on")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True,
                                        name="catalog300-fixture")

    def start(self, timeout: float = 15.0) -> RunningFixture:
        self._thread.start()
        deadline = time.monotonic() + timeout
        while not self._server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("catalog300 fixture did not start")
            time.sleep(0.05)
        return self

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)

    def __enter__(self) -> RunningFixture:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

