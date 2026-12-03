"""Minimal Telegram Bot API client for the optional notification bot (ARCH §7.3).

Three methods are needed (``getMe``, ``getUpdates`` while binding, ``sendMessage``), so
this is the standard library instead of a bot framework (ADR 0038): no DNS in the run
container, so the client connects to a pinned address inside Telegram's ranges and still
verifies the certificate for ``api.telegram.org``. The token is part of the URL path and
never appears in an error or a log line.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import socket
import ssl
from typing import Any
from urllib.parse import urlsplit

from selfmcp_tg import net

TIMEOUT_S = 10.0
MAX_BODY = 2 * 1024 * 1024
TEXT_MAX = 4096


class BotApiError(Exception):
    def __init__(self, message: str, *, code: int = 0, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class _Pinned(http.client.HTTPSConnection):
    """TLS to a fixed address, SNI and certificate check for the real host name."""

    def __init__(self, address: str, host: str, *, timeout: float,
                 context: ssl.SSLContext) -> None:
        super().__init__(host, 443, timeout=timeout, context=context)
        self._address = address
        self._ctx = context

    def connect(self) -> None:
        sock = socket.create_connection((self._address, 443), self.timeout)
        self.sock = self._ctx.wrap_socket(sock, server_hostname=self.host)


def check_base(base: str) -> str:
    """Empty = the real Bot API. Anything else must be plain HTTP on loopback (tests)."""
    if not base:
        return ""
    u = urlsplit(base)
    if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost") or not u.port \
            or u.path.strip("/") or u.query or u.fragment or u.username:
        raise ValueError("bot API base must be empty or http://127.0.0.1:<port>")
    return f"http://{u.hostname}:{u.port}"


class BotApi:
    def __init__(self, token: str, *, base: str = "", timeout_s: float = TIMEOUT_S) -> None:
        self.token = token
        self.base = check_base(base)
        self.timeout_s = timeout_s

    def _connections(self, timeout: float) -> list[http.client.HTTPConnection]:
        if self.base:
            u = urlsplit(self.base)
            return [http.client.HTTPConnection(u.hostname or "", u.port, timeout=timeout)]
        ctx = ssl.create_default_context()
        return [_Pinned(a, net.BOT_API_HOST, timeout=timeout, context=ctx)
                for a in net.BOT_API_ADDRS]

    def _call(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        body = json.dumps(params, separators=(",", ":")).encode()
        last = "no address"
        for conn in self._connections(timeout):
            try:
                conn.request("POST", f"/bot{self.token}/{method}", body=body,
                             headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                raw = resp.read(MAX_BODY + 1)
            except (OSError, http.client.HTTPException) as exc:
                last = type(exc).__name__
                continue
            finally:
                conn.close()
            if len(raw) > MAX_BODY:
                raise BotApiError("bot API answer too large")
            try:
                data = json.loads(raw)
            except ValueError:
                raise BotApiError(f"bot API answered {resp.status}", code=resp.status) from None
            if not isinstance(data, dict) or data.get("ok") is not True:
                params_ = data.get("parameters") if isinstance(data, dict) else None
                retry = params_.get("retry_after") if isinstance(params_, dict) else None
                desc = str(data.get("description", ""))[:200] if isinstance(data, dict) else ""
                code = data.get("error_code") if isinstance(data, dict) else None
                raise BotApiError(desc or "bot API refused the call",
                                  code=code if isinstance(code, int) else resp.status,
                                  retry_after=retry if isinstance(retry, int) else None)
            return data.get("result")
        raise BotApiError(f"bot API unreachable ({last})")

    async def call(self, method: str, params: dict[str, Any] | None = None, *,
                   timeout_s: float | None = None) -> Any:
        return await asyncio.to_thread(self._call, method, params or {},
                                       timeout_s or self.timeout_s)

    async def get_me(self) -> dict[str, Any]:
        me = await self.call("getMe")
        if not isinstance(me, dict) or not isinstance(me.get("id"), int):
            raise BotApiError("bot API: unexpected getMe answer")
        return me

    async def get_updates(self, offset: int = 0, *, limit: int = 50) -> list[dict[str, Any]]:
        res = await self.call("getUpdates", {"offset": offset, "limit": limit, "timeout": 0,
                                             "allowed_updates": ["message"]})
        return [u for u in res if isinstance(u, dict)] if isinstance(res, list) else []

    async def send_message(self, chat_id: int, text: str, *, button_text: str = "",
                           button_url: str = "") -> None:
        params: dict[str, Any] = {
            "chat_id": chat_id, "text": text[:TEXT_MAX],
            "link_preview_options": {"is_disabled": True}}
        if button_url:
            params["reply_markup"] = {"inline_keyboard": [[
                {"text": button_text or "Open", "url": button_url}]]}
        await self.call("sendMessage", params)
