"""The few Telegram Bot API calls the owner bot makes (ADR 0102).

Direct HTTPS from the app container to ``api.telegram.org`` with normal DNS and
certificate checks: the app sits on the ``edge`` network, which has outbound internet (the
egress proxy and the runner firewall are for connector runners only). Long polling
(``getUpdates`` with a timeout) means no inbound port or webhook. The token is part of the
URL path and never appears in an error, a log line or a result.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

API = "https://api.telegram.org"
TIMEOUT_S = 10.0
LONG_POLL_S = 25
TEXT_MAX = 4096


class BotApiError(Exception):
    def __init__(self, message: str, *, code: int = 0, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def check_base(base: str) -> str:
    """Empty = the real Bot API. Anything else must be plain HTTP on loopback (tests)."""
    if not base:
        return API
    u = urlsplit(base)
    if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost") or not u.port \
            or u.path.strip("/") or u.query or u.fragment or u.username:
        raise ValueError("bot API base must be empty or http://127.0.0.1:<port>")
    return f"http://{u.hostname}:{u.port}"


def looks_like_token(token: str) -> bool:
    head, _, tail = token.partition(":")
    return head.isdigit() and 20 <= len(tail) <= 80 and all(
        c.isalnum() or c in "-_" for c in tail)


class BotApi:
    def __init__(self, token: str, *, base: str = "", timeout_s: float = TIMEOUT_S) -> None:
        self._token = token
        self.base = check_base(base)
        self.timeout_s = timeout_s

    def __repr__(self) -> str:
        return f"<BotApi {self.base}>"

    async def call(self, method: str, params: dict[str, Any] | None = None, *,
                   timeout_s: float | None = None) -> Any:
        url = f"{self.base}/bot{self._token}/{method}"
        try:
            async with httpx.AsyncClient(timeout=timeout_s or self.timeout_s,
                                         follow_redirects=False) as client:
                resp = await client.post(url, json=params or {})
        except httpx.HTTPError as exc:
            raise BotApiError(f"Telegram unreachable ({type(exc).__name__})") from None
        try:
            data = resp.json()
        except ValueError:
            raise BotApiError(f"Telegram answered {resp.status_code}",
                              code=resp.status_code) from None
        if not isinstance(data, dict) or data.get("ok") is not True:
            d = data if isinstance(data, dict) else {}
            raw_p = d.get("parameters")
            p = raw_p if isinstance(raw_p, dict) else {}
            retry = p.get("retry_after")
            code = d.get("error_code")
            desc = str(d.get("description", ""))[:200].replace(self._token, "***")
            raise BotApiError(desc or "Telegram refused the call",
                              code=code if isinstance(code, int) else resp.status_code,
                              retry_after=retry if isinstance(retry, int) else None)
        return data.get("result")

    async def get_me(self) -> dict[str, Any]:
        me = await self.call("getMe")
        if not isinstance(me, dict) or not isinstance(me.get("id"), int):
            raise BotApiError("Telegram: unexpected getMe answer")
        return me

    async def get_updates(self, offset: int, *, wait_s: int = LONG_POLL_S
                          ) -> list[dict[str, Any]]:
        res = await self.call("getUpdates", {
            "offset": offset, "limit": 50, "timeout": wait_s,
            "allowed_updates": ["message", "callback_query"]}, timeout_s=wait_s + 10)
        return [u for u in res if isinstance(u, dict)] if isinstance(res, list) else []

    async def send(self, chat_id: int, text: str,
                   keyboard: list[list[dict[str, str]]] | None = None) -> int:
        params: dict[str, Any] = {"chat_id": chat_id, "text": text[:TEXT_MAX],
                                  "link_preview_options": {"is_disabled": True}}
        if keyboard:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        res = await self.call("sendMessage", params)
        mid = res.get("message_id") if isinstance(res, dict) else None
        if not isinstance(mid, int):
            raise BotApiError("Telegram: unexpected sendMessage answer")
        return mid

    async def edit(self, chat_id: int, message_id: int, text: str,
                   keyboard: list[list[dict[str, str]]] | None = None) -> None:
        params: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id,
                                  "text": text[:TEXT_MAX],
                                  "link_preview_options": {"is_disabled": True},
                                  "reply_markup": {"inline_keyboard": keyboard or []}}
        try:
            await self.call("editMessageText", params)
        except BotApiError as exc:
            if "not modified" not in str(exc):
                raise

    async def answer(self, callback_id: str, text: str = "") -> None:
        await self.call("answerCallbackQuery",
                        {"callback_query_id": callback_id, "text": text[:190]})
