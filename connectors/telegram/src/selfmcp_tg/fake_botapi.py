"""A fake Telegram Bot API on loopback, for tests (PLAN M2b). Not used at run time.

Serves ``/bot<token>/getMe|getUpdates|sendMessage`` like the real API does for the three
calls the connector makes. Tests script the other side with ``user_says`` and read what
the bot sent from ``sent``.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

BOT_ID = 7000001
TOKEN = f"{BOT_ID}:fixture-bot-token"  # fixture value, not a real token
USERNAME = "fixture_notify_bot"


class FakeBotApi:
    def __init__(self, token: str = TOKEN, username: str = USERNAME) -> None:
        self.token = token
        self.username = username
        self.bot_id = int(token.split(":")[0])
        self.updates: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.reject_buttons = False  # like the real API for URLs it does not accept
        self.fail_with: dict[str, Any] | None = None
        self._next_update = 1
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    # ---- the other side of the chat
    def user_says(self, user_id: int, text: str, *, chat_type: str = "private",
                  chat_id: int | None = None, is_bot: bool = False) -> None:
        with self._lock:
            self.updates.append({"update_id": self._next_update, "message": {
                "message_id": self._next_update, "date": 0, "text": text,
                "from": {"id": user_id, "is_bot": is_bot, "first_name": "Fixture"},
                "chat": {"id": chat_id if chat_id is not None else user_id,
                         "type": chat_type}}})
            self._next_update += 1

    # ---- API
    def handle(self, token: str, method: str, params: dict[str, Any]) -> tuple[int, Any]:
        with self._lock:
            self.calls.append(method)
            if token != self.token:
                return 401, {"ok": False, "error_code": 401, "description": "Unauthorized"}
            if self.fail_with is not None:
                return int(self.fail_with.get("error_code", 400)), self.fail_with
            if method == "getMe":
                return 200, {"ok": True, "result": {"id": self.bot_id, "is_bot": True,
                                                    "username": self.username}}
            if method == "getUpdates":
                offset = int(params.get("offset") or 0)
                self.updates = [u for u in self.updates if u["update_id"] >= offset]
                return 200, {"ok": True, "result": list(self.updates)}
            if method == "sendMessage":
                if self.reject_buttons and "reply_markup" in params:
                    return 400, {"ok": False, "error_code": 400,
                                 "description": "Bad Request: BUTTON_URL_INVALID"}
                self.sent.append(params)
                return 200, {"ok": True, "result": {"message_id": len(self.sent)}}
            return 404, {"ok": False, "error_code": 404, "description": "Not Found"}

    # ---- server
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
