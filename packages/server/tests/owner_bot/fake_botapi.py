"""A fake Telegram Bot API on loopback for the owner bot tests (ADR 0102).

Serves ``/bot<token>/<method>`` for the calls the owner bot makes. Tests play the other
side with ``user_says`` and ``press`` and read what the bot did from ``sent``, ``edits``
and ``answers``.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

BOT_ID = 7000002
# fixture value, built at run time: not a real token
TOKEN = f"{BOT_ID}:" + "fixture" + "-owner-bot-token-0123456789"
USERNAME = "fixture_owner_bot"


class FakeBotApi:
    def __init__(self, token: str = TOKEN, username: str = USERNAME) -> None:
        self.token, self.username = token, username
        self.bot_id = int(token.split(":")[0])
        self.updates: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self._next = 1
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    # ---- the other side
    def _add(self, upd: dict[str, Any]) -> None:
        with self._lock:
            upd["update_id"] = self._next
            self._next += 1
            self.updates.append(upd)

    def user_says(self, user_id: int, text: str, *, chat_type: str = "private",
                  chat_id: int | None = None, is_bot: bool = False) -> None:
        self._add({"message": {
            "message_id": self._next, "date": 0, "text": text,
            "from": {"id": user_id, "is_bot": is_bot, "first_name": "Fixture"},
            "chat": {"id": chat_id if chat_id is not None else user_id, "type": chat_type}}})

    def press(self, user_id: int, data: str, *, message_id: int,
              chat_id: int | None = None) -> None:
        self._add({"callback_query": {
            "id": f"cq{self._next}", "data": data,
            "from": {"id": user_id, "is_bot": False, "first_name": "Fixture"},
            "message": {"message_id": message_id, "date": 0,
                        "chat": {"id": chat_id if chat_id is not None else user_id,
                                 "type": "private"}}}})

    def buttons(self, msg: dict[str, Any]) -> dict[str, str]:
        """``text -> callback_data or url`` of one sent message."""
        out: dict[str, str] = {}
        for row in (msg.get("reply_markup") or {}).get("inline_keyboard") or []:
            for b in row:
                out[b["text"]] = b.get("callback_data") or b.get("url") or ""
        return out

    # ---- API
    def handle(self, token: str, method: str, params: dict[str, Any]) -> tuple[int, Any]:
        with self._lock:
            self.calls.append(method)
            if token != self.token:
                return 401, {"ok": False, "error_code": 401, "description": "Unauthorized"}
            if method == "getMe":
                return 200, {"ok": True, "result": {"id": self.bot_id, "is_bot": True,
                                                    "username": self.username}}
            if method == "getUpdates":
                offset = int(params.get("offset") or 0)
                self.updates = [u for u in self.updates if u["update_id"] >= offset]
                return 200, {"ok": True, "result": list(self.updates)}
            if method == "sendMessage":
                for row in (params.get("reply_markup") or {}).get("inline_keyboard") or []:
                    for b in row:
                        if len(b.get("callback_data", "").encode()) > 64:
                            return 400, {"ok": False, "error_code": 400,
                                         "description": "Bad Request: BUTTON_DATA_INVALID"}
                params = {**params, "message_id": len(self.sent) + 1}
                self.sent.append(params)
                return 200, {"ok": True, "result": {"message_id": params["message_id"]}}
            if method == "editMessageText":
                self.edits.append(params)
                return 200, {"ok": True, "result": True}
            if method == "answerCallbackQuery":
                self.answers.append(params)
                return 200, {"ok": True, "result": True}
            return 404, {"ok": False, "error_code": 404, "description": "Not Found"}

    def start(self) -> str:
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                parts = self.path.strip("/").split("/")
                size = int(self.headers.get("Content-Length") or 0)
                try:
                    params = json.loads(self.rfile.read(size) or b"{}")
                except ValueError:
                    params = {}
                if len(parts) == 2 and parts[0].startswith("bot"):
                    status, body = api.handle(parts[0][3:], parts[1], params)
                else:
                    status, body = 404, {"ok": False, "error_code": 404}
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
