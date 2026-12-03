"""Remote upstream over Streamable HTTP via the SDK ``Client`` (ARCH §4.1, §4.2).

- Dual era: ``mode="auto"`` probes ``server/discover`` and falls back to ``initialize``.
- One short-lived connection per call/list (stateless; headers resolved per request).
- Header secrets come from the ``SecretResolver`` (cached ``header_cache_ttl_s``) and are
  registered with the scrubber.
- Circuit breaker: ``breaker_failures`` consecutive failures -> open ``breaker_open_s``.
- ``watch()``: a long-lived connection that listens for ``tools/list_changed``
  (``subscriptions/listen`` on modern servers, session notification on legacy ones).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from fnmatch import fnmatchcase
from typing import Any, Literal

import httpx2
from mcp import Client
from mcp import types as mcp_types
from mcp.client.streamable_http import streamable_http_client
from mcp.client.subscriptions import ListenNotSupportedError

from selfmcp_core import __version__
from selfmcp_core.contracts import (
    CallContext,
    SecretError,
    SecretResolver,
    ToolDef,
    ToolResult,
    VaultLocked,
)
from selfmcp_core.contracts.tools import ToolsChangedCallback
from selfmcp_core.scrub import Scrubber, default_scrubber
from selfmcp_server.gateway.effects import classify
from selfmcp_server.gateway.store import UpstreamRecord

log = logging.getLogger(__name__)


class UpstreamError(Exception):
    """Transport/protocol failure talking to an upstream (message already scrubbed)."""

    code = "upstream_error"


class UpstreamUnavailable(UpstreamError):
    code = "upstream_unavailable"


class CircuitBreaker:
    def __init__(self, failures: int, open_s: float,
                 now: Callable[[], float] = time.monotonic) -> None:
        self.threshold = failures
        self.open_s = open_s
        self.now = now
        self.consecutive = 0
        self.opened_at: float | None = None

    @property
    def state(self) -> Literal["closed", "open", "half_open"]:
        if self.opened_at is None:
            return "closed"
        return "half_open" if self.now() - self.opened_at >= self.open_s else "open"

    def allow(self) -> bool:
        return self.state != "open"

    def success(self) -> None:
        self.consecutive, self.opened_at = 0, None

    def failure(self) -> None:
        self.consecutive += 1
        if self.consecutive >= self.threshold or self.state == "half_open":
            self.opened_at = self.now()


def to_tool_result(r: mcp_types.CallToolResult) -> ToolResult:
    content = [b.model_dump(by_alias=True, exclude_none=True, mode="json") for b in r.content]
    return ToolResult(content=content, structured=r.structured_content,
                      is_error=bool(r.is_error))


class RemoteUpstream:
    kind: Literal["builtin", "remote", "runner"] = "remote"

    def __init__(self, rec: UpstreamRecord, *, secrets: Callable[[], SecretResolver | None],
                 breaker_failures: int = 5, breaker_open_s: float = 60.0,
                 header_cache_ttl_s: float = 600.0, connect_timeout_s: float = 10.0,
                 call_timeout_s: float = 900.0, scrubber: Scrubber | None = None,
                 transport: Callable[[], httpx2.AsyncBaseTransport] | None = None) -> None:
        self.rec = rec
        # Connector remotes pass the SSRF-guarded ``PinnedTransport`` (ADR 0033).
        self._transport = transport
        self.id = rec.id
        self.namespace = rec.ns
        self._secrets = secrets
        self.breaker = CircuitBreaker(breaker_failures, breaker_open_s)
        self.header_cache_ttl_s = header_cache_ttl_s
        self.connect_timeout_s = connect_timeout_s
        self.call_timeout_s = call_timeout_s
        self.scrubber = scrubber or default_scrubber
        self._header_cache: tuple[float, dict[str, str]] | None = None
        self._callbacks: list[ToolsChangedCallback] = []
        self._watch_task: asyncio.Task[None] | None = None
        self.last_error: str | None = None
        self.tool_count = 0
        self.protocol_version: str | None = None  # last negotiated (era is per connection)

    # ---- headers
    async def _headers(self) -> dict[str, str]:
        now = time.monotonic()
        if self._header_cache and now - self._header_cache[0] < self.header_cache_ttl_s:
            return dict(self._header_cache[1])
        headers: dict[str, str] = {}
        if self.rec.header_refs:
            resolver = self._secrets()
            if resolver is None:
                raise VaultLocked("no secret resolver configured for header secrets")
            for name, ref in sorted(self.rec.header_refs.items()):
                value = await resolver.resolve(ref, upstream_id=self.id, slot=f"header:{name}")
                self.scrubber.add_secret(value)
                headers[name] = value
        self._header_cache = (now, headers)
        return dict(headers)

    def invalidate_headers(self) -> None:
        self._header_cache = None

    @asynccontextmanager
    async def _client(self, *, read_timeout: float, message_handler: Any = None,
                      elicitation_callback: Any = None) -> AsyncIterator[Client]:
        headers = await self._headers()
        timeout = httpx2.Timeout(self.connect_timeout_s, read=read_timeout)
        extra: dict[str, Any] = {}
        if self._transport is not None:
            extra = {"transport": self._transport(), "trust_env": False}
        async with httpx2.AsyncClient(headers=headers, timeout=timeout, **extra) as http:
            client = Client(streamable_http_client(self.rec.url, http_client=http),
                            client_info=mcp_types.Implementation(name="selfmcp-gateway",
                                                                 version=__version__),
                            read_timeout_seconds=read_timeout, cache=None,
                            message_handler=message_handler,
                            elicitation_callback=elicitation_callback)
            async with client:
                self.protocol_version = client.protocol_version
                yield client

    def _fail(self, exc: BaseException, *, count: bool = True) -> UpstreamError:
        while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
            exc = exc.exceptions[0]  # the SDK wraps transport errors in task groups
        msg = self.scrubber.scrub(f"{type(exc).__name__}: {exc}")[:500]
        if count:
            self.breaker.failure()
            self.last_error = msg
        return UpstreamError(msg)

    # ---- ToolProvider
    async def list_tools(self) -> list[ToolDef]:
        if not self.breaker.allow():
            raise UpstreamUnavailable(f"upstream {self.namespace} is unavailable (circuit open)")
        tools: list[mcp_types.Tool] = []
        try:
            async with self._client(read_timeout=60.0) as c:
                cursor: str | None = None
                for _ in range(100):
                    page = await c.list_tools(cursor=cursor)
                    tools += page.tools
                    cursor = page.next_cursor
                    if not cursor:
                        break
        # A header secret that cannot be resolved (vault locked, not bound) is not an
        # upstream failure: no breaker count, and the caller maps it to vault_locked/denied.
        except (UpstreamError, SecretError, asyncio.CancelledError):
            raise
        except Exception as exc:
            raise self._fail(exc) from None
        self.breaker.success()
        self.last_error = None
        self.tool_count = len(tools)
        return [self._tool_def(t) for t in tools]

    def _tool_def(self, t: mcp_types.Tool) -> ToolDef:
        ann = t.annotations.model_dump(by_alias=True, exclude_none=True) if t.annotations else None
        return ToolDef(
            name=t.name, description=t.description or "",
            input_schema=dict(t.input_schema or {"type": "object"}), annotations=ann,
            effect=classify(t.name, declared=None, rules=self.rec.effects, annotations=ann),
            secret_slots=tuple(self.rec.secret_slots.get(t.name, ())),
            long_running=any(fnmatchcase(t.name, p) for p in self.rec.long_running))

    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        if not self.breaker.allow():
            raise UpstreamUnavailable(f"upstream {self.namespace} is unavailable (circuit open)")
        # Upstream questions go to the owner's Inbox (ADR 0036): with a session for this
        # call the client declares elicitation and answers through it; without one the
        # upstream is told the client cannot be asked, as before.
        from selfmcp_server.gateway.elicit_relay import current_session

        session = current_session.get()
        try:
            async with self._client(
                    read_timeout=self.call_timeout_s,
                    elicitation_callback=session.callback if session else None) as c:
                r = await c.call_tool(name, args)
        # A header secret that cannot be resolved (vault locked, not bound) is not an
        # upstream failure: no breaker count, and the caller maps it to vault_locked/denied.
        except (UpstreamError, SecretError, asyncio.CancelledError):
            raise
        except Exception as exc:
            if session is not None and session.waiting:
                # It was told to wait for the owner (ADR 0036) and failed the call: the
                # expected reaction to ``cancel``, not a broken upstream. No breaker count;
                # the instance provider answers with the Inbox notice (ADR 0044).
                raise self._fail(exc, count=False) from None
            if "401" in str(exc) or "403" in str(exc):
                self.invalidate_headers()
            raise self._fail(exc) from None
        self.breaker.success()
        return to_tool_result(r)

    def on_tools_changed(self, cb: ToolsChangedCallback) -> None:
        self._callbacks.append(cb)

    async def _fire(self) -> None:
        for cb in list(self._callbacks):
            try:
                await cb()
            except Exception:
                log.warning("tools-changed callback failed", exc_info=True,
                            extra={"fields": {"upstream": self.namespace}})

    # ---- list_changed watcher
    def start_watch(self) -> None:
        if self._watch_task is None:
            self._watch_task = asyncio.get_running_loop().create_task(self._watch())

    async def stop_watch(self) -> None:
        task, self._watch_task = self._watch_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _watch(self) -> None:
        backoff, first = 1.0, True
        while True:
            try:
                await self._watch_once(resync=not first)
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.info("list_changed watch dropped; reconnecting", extra={"fields": {
                    "upstream": self.namespace, "error_code": type(exc).__name__}})
            first = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300.0)

    async def _watch_once(self, *, resync: bool) -> None:
        legacy_event = asyncio.Event()

        async def on_message(msg: Any) -> None:
            if isinstance(msg, mcp_types.ToolListChangedNotification):
                legacy_event.set()

        async with self._client(read_timeout=3600.0, message_handler=on_message) as c:
            if resync:  # events may have been missed while disconnected
                await self._fire()
            try:
                async with c.listen(tools_list_changed=True) as sub:
                    async for _event in sub:
                        await self._fire()
                    return
            except ListenNotSupportedError:
                pass
            while True:  # legacy era: notifications arrive on the session stream
                await legacy_event.wait()
                legacy_event.clear()
                await self._fire()


ToolsChanged = Callable[[], Awaitable[None]]
