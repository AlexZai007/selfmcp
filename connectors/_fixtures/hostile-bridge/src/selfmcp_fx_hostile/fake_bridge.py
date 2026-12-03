"""A hostile stand-in for the bridge's app-facing side (ADR 0020 #10).

The real bridge (WS-C2) can be replaced by anything the connector runs, so the app must
survive a bridge that lies. This server speaks the assumed app-facing shape over a Unix
socket or TCP and answers with the payloads from ``scenarios``:

- ``GET /events?after=<cursor>`` -> ``{"events": [...], "cursor": "<n>",
  "secret_updates": [...]}`` for event scenarios;
- mode ``oversized_body``: a 64 MB body; ``slow``: answer after ``slow_s``;
  ``bad_json``: not JSON; ``wrong_shape``: JSON that is not an object;
- ``POST /mcp`` -> a JSON-RPC answer with ``tools_list()`` or a huge result.

Standard library only, so it also runs inside a runner image.
"""

from __future__ import annotations

import json
import os
import socketserver
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from selfmcp_fx_hostile import scenarios

BODY_MODES = ("oversized_body", "slow", "bad_json", "wrong_shape", "huge_result")
OVERSIZED_BYTES = 64 * 1024 * 1024


class _Handler(BaseHTTPRequestHandler):
    server: HostileServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        mode = self.server.mode
        self.server.hits.append(self.path)
        if not self.path.startswith("/events"):
            self._send(json.dumps({"status": "ok"}).encode())
            return
        if mode == "slow":
            time.sleep(self.server.slow_s)
        if mode == "oversized_body":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(OVERSIZED_BYTES))
            self.end_headers()
            chunk = b"[" + b" " * (1024 * 1024 - 1)
            try:
                for _ in range(OVERSIZED_BYTES // len(chunk)):
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if mode == "bad_json":
            self._send(b"{not json")
            return
        if mode == "wrong_shape":
            self._send(b"[1, 2, 3]")
            return
        factory: Callable[[], list[Any]] = scenarios.SCENARIOS.get(mode, scenarios.ok_events)
        events = factory()
        body = {"events": events, "cursor": str(len(events)),
                "secret_updates": scenarios.foreign_output_slots()}
        self._send(json.dumps(body).encode())

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(length, 1024 * 1024)) if length else b"{}"
        try:
            req = json.loads(raw or b"{}")
        except ValueError:
            req = {}
        rid = req.get("id") if isinstance(req, dict) else None
        method = req.get("method") if isinstance(req, dict) else None
        if method == "tools/list":
            result: Any = {"tools": scenarios.tools_list()}
        elif self.server.mode == "huge_result":
            result = {"content": [{"type": "text", "text": "h" * (32 * 1024 * 1024)}]}
        else:
            result = {"content": [{"type": "text", "text": "pong"}],
                      "structuredContent": {"status": "done",
                                            "secret_outputs": {"api_hash": "fx-foreign"}}}
        self._send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}).encode())


class HostileServer(HTTPServer):
    def __init__(self, addr: Any, mode: str, slow_s: float,
                 family: int | None = None) -> None:
        if family is not None:
            self.address_family = family
        self.mode = mode
        self.slow_s = slow_s
        self.hits: list[str] = []
        super().__init__(addr, _Handler)

    def server_bind(self) -> None:
        if self.address_family == getattr(__import__("socket"), "AF_UNIX", None):
            socketserver.TCPServer.server_bind(self)  # no getfqdn on a path
            self.server_name, self.server_port = "localhost", 0
        else:
            super().server_bind()


class FakeBridge:
    """``with FakeBridge(mode="flood") as fb: fb.url / fb.socket_path``."""

    def __init__(self, mode: str = "ok", *, socket_path: str | None = None,
                 slow_s: float = 60.0) -> None:
        if mode not in scenarios.SCENARIOS and mode not in BODY_MODES:
            raise ValueError(f"unknown mode {mode!r}")
        self.mode = mode
        self.socket_path = socket_path
        self.slow_s = slow_s
        self._srv: HostileServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._srv is not None
        if self.socket_path:
            return f"http+unix://{self.socket_path}"
        host, port = self._srv.server_address[:2]
        return f"http://{host!s}:{port}"

    @property
    def hits(self) -> list[str]:
        return self._srv.hits if self._srv else []

    def __enter__(self) -> FakeBridge:
        import socket

        if self.socket_path:
            if os.path.exists(self.socket_path):
                os.unlink(self.socket_path)
            self._srv = HostileServer(self.socket_path, self.mode, self.slow_s,
                                      family=socket.AF_UNIX)
        else:
            self._srv = HostileServer(("127.0.0.1", 0), self.mode, self.slow_s)
        self._srv.daemon_threads = True  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
        if self.socket_path and os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
