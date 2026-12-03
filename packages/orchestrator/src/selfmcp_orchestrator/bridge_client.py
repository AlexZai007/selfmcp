"""App-side client of one runner's bridge over its Unix socket (ARCH §4.8, §4.9).

The app mounts the whole ``selfmcp-bridge-sockets`` volume; ``RunnerStatus.socket`` is the
path inside it and ``RunnerStatus.app_token`` the bearer. Everything read here comes from an
untrusted bridge: callers re-validate (sizes are capped here, meaning is checked by WS-C3).
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

RESPONSE_MAX = 8 * 1024 * 1024
STREAM_EVENT_MAX = 1024 * 1024  # one child-initiated message (the bridge caps a line too)
STREAM_IDLE_S = 60.0  # the bridge sends a keepalive every 15 s
# Set on every message of ``server_messages`` (a value from the child is overwritten): the
# ids of this app's requests that were waiting for the child when it sent the message, as
# the bridge reported them; None when the bridge said nothing.
PENDING_KEY = "_bridge_pending"
PENDING_MAX = 256


class BridgeError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"bridge {status}: {message}")
        self.status, self.message = status, message


def _sse_json(event: bytes) -> dict[str, Any] | None:
    """The JSON object of one SSE event (``data:`` lines joined); None for keepalive
    comments and anything that is not a JSON object."""
    data = [ln[5:].lstrip(b" ") for ln in event.split(b"\n") if ln.startswith(b"data:")]
    if not data:
        return None
    try:
        msg = json.loads(b"\n".join(data))
    except ValueError:
        return None
    return msg if isinstance(msg, dict) else None


def _sse_pending(event: bytes) -> list[Any] | None:
    for ln in event.split(b"\n"):
        if ln.startswith(b"pending:"):
            try:
                ids = json.loads(ln[8:])
            except ValueError:
                return None
            return ids[:PENDING_MAX] if isinstance(ids, list) else None
    return None


class BridgeClient:
    def __init__(self, sockets_dir: str, *, timeout_s: float = 60.0) -> None:
        self.dir = sockets_dir
        self.timeout_s = timeout_s

    def _client(self, socket_rel: str, token: str, timeout_s: float) -> httpx.AsyncClient:
        path = os.path.normpath(os.path.join(self.dir, socket_rel))
        if not path.startswith(os.path.normpath(self.dir) + os.sep):
            raise BridgeError(400, "socket path escapes the sockets directory")
        return httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=path),
                                 base_url="http://bridge", timeout=timeout_s,
                                 headers={"Authorization": f"Bearer {token}"})

    async def _get(self, socket_rel: str, token: str, path: str,
                   params: dict[str, Any], timeout_s: float) -> Any:
        async with (self._client(socket_rel, token, timeout_s) as c,
                    c.stream("GET", path, params=params) as r):
            body = await self._read(r)
        return self._json(r.status_code, body)

    @staticmethod
    async def _read(r: httpx.Response) -> bytes:
        buf = bytearray()
        async for chunk in r.aiter_bytes():
            buf += chunk
            if len(buf) > RESPONSE_MAX:
                raise BridgeError(502, "bridge response over the size cap")
        return bytes(buf)

    @staticmethod
    def _json(status: int, body: bytes) -> Any:
        try:
            data = json.loads(body or b"null")
        except ValueError:
            raise BridgeError(502, "bridge answered with non-JSON") from None
        if status >= 400:
            msg = data.get("error", "") if isinstance(data, dict) else ""
            raise BridgeError(status, str(msg)[:300])
        return data

    async def rpc(self, socket_rel: str, token: str, message: dict[str, Any],
                  timeout_s: float | None = None) -> Any:
        """POST one JSON-RPC message to the connector; returns the decoded response
        (None for notifications)."""
        t = timeout_s or self.timeout_s
        async with (self._client(socket_rel, token, t + 5) as c,
                    c.stream("POST", "/mcp", json=message) as r):
            body = await self._read(r)
        if r.status_code == 202:
            return None
        return self._json(r.status_code, body)

    async def call_tool(self, socket_rel: str, token: str, name: str,
                        arguments: dict[str, Any], *, request_id: int | str = 1,
                        timeout_s: float | None = None) -> Any:
        return await self.rpc(socket_rel, token, {
            "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}, timeout_s)

    @asynccontextmanager
    async def server_messages(self, socket_rel: str, token: str
                              ) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        """The connector's own messages (requests such as ``elicitation/create`` and
        notifications) from the bridge's ``GET /mcp`` stream. Entering the context means
        the stream is open: a reader exists before anything declares that the connector
        may ask questions (ADR 0044). The iterator ends when the bridge closes the stream
        and raises ``BridgeError`` on an oversized event; answers go back through ``rpc``.
        Each message is one JSON object; anything else is skipped. The bridge serves one
        reader per connector: opening a second stream ends the first, and the connector's
        requests that got no answer yet are sent again on the new one."""
        timeout = httpx.Timeout(10.0, read=STREAM_IDLE_S)
        async with (self._client(socket_rel, token, 10.0) as c,
                    c.stream("GET", "/mcp", timeout=timeout,
                             headers={"Accept": "text/event-stream"}) as r):
            if r.status_code != 200:
                raise BridgeError(r.status_code, "no server message stream")

            async def messages() -> AsyncIterator[dict[str, Any]]:
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    while (end := buf.find(b"\n\n")) >= 0:
                        event, buf = bytes(buf[:end]), buf[end + 2:]
                        if len(event) > STREAM_EVENT_MAX:
                            raise BridgeError(502, "server message over the size cap")
                        msg = _sse_json(event)
                        if msg is not None:
                            msg[PENDING_KEY] = _sse_pending(event)
                            yield msg
                    if len(buf) > STREAM_EVENT_MAX:  # untrusted peer: never buffer on
                        raise BridgeError(502, "server message over the size cap")

            yield messages()

    async def events(self, socket_rel: str, token: str, after: int = 0, wait_s: float = 20,
                     limit: int = 500) -> dict[str, Any]:
        data = await self._get(socket_rel, token, "/events",
                               {"after": after, "wait": wait_s, "limit": limit}, wait_s + 10)
        if not isinstance(data, dict) or not isinstance(data.get("events"), list):
            raise BridgeError(502, "malformed events page")
        return data

    async def secret_updates(self, socket_rel: str, token: str, after: int = 0,
                             wait_s: float = 0) -> dict[str, Any]:
        data = await self._get(socket_rel, token, "/secret_updates",
                               {"after": after, "wait": wait_s}, wait_s + 10)
        if not isinstance(data, dict) or not isinstance(data.get("updates"), list):
            raise BridgeError(502, "malformed secret update page")
        return data

    async def health(self, socket_rel: str, token: str) -> dict[str, Any]:
        data = await self._get(socket_rel, token, "/healthz", {}, 10)
        return data if isinstance(data, dict) else {}
