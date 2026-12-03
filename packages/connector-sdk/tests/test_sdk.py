import ast
import json
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

import selfmcp_connector_sdk as sdk
from selfmcp_connector_sdk import bridge, log, setup

SRC = Path(sdk.__file__).parent


def test_sdk_imports_stdlib_only():
    allowed_prefix = ("selfmcp_connector_sdk", "__future__")
    for py in SRC.glob("*.py"):
        for node in ast.walk(ast.parse(py.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for n in names:
                top = n.split(".")[0]
                assert n.startswith(allowed_prefix) or top in sys.stdlib_module_names, n


def test_password_step_is_sensitive_and_valid_shape():
    r = setup.need_input("password", "Cloud password",
                         {"password": setup.password_field("Password")})
    assert r["step"]["sensitive"] is True
    assert r["step"]["schema"]["required"] == ["password"]
    with pytest.raises(ValueError):
        setup.need_input("Bad Step", "x", {})


def test_done_and_error_shapes():
    assert setup.done(account_label="@a", secret_outputs={"session": "s"}) == {
        "status": "done", "secret_outputs": {"session": "s"}, "account_label": "@a"}
    assert setup.error("expired", restart=True)["restart"] is True


def test_parse_request():
    r = setup.parse_request({"session": "st_1", "step": "code", "answers": {"code": "98765"}})
    assert r.step == "code" and r.answers == {"code": "98765"} and "98765" not in repr(r)
    with pytest.raises(ValueError):
        setup.parse_request({})


def test_event_encoding_limits():
    with pytest.raises(ValueError):
        bridge.encode_event("__setup", {})
    with pytest.raises(ValueError):
        bridge.encode_event("x", {"a": "b" * (17 * 1024)})


def test_emit_posts_to_bridge(monkeypatch):
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append((self.path, body, self.headers.get("Authorization")))
            self.send_response(202)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("SELFMCP_BRIDGE_URL", f"http://127.0.0.1:{srv.server_port}")
        monkeypatch.setenv("SELFMCP_BRIDGE_TOKEN", "tok")
        # a runner with egress: proxy env set, NO_PROXY empty; loopback must not use it
        for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
            monkeypatch.setenv(k, "http://127.0.0.1:9")
        for k in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(k, "")
        bridge.emit("message.received", {"preview": "hi"})
        bridge.secret_update("session", "v")
    finally:
        srv.shutdown()
    assert got[0] == ("/emit", {"type": "message.received", "data": {"preview": "hi"}},
                      "Bearer tok")
    assert got[1][0] == "/secret_update"


def test_emit_unreachable_bridge_raises(monkeypatch):
    monkeypatch.setenv("SELFMCP_BRIDGE_URL", "http://127.0.0.1:9")
    with pytest.raises(bridge.BridgeError):
        bridge.emit("x", {})


def test_logger_redacts_registered_values(caplog):
    log.register_secret("planted-answer-123")
    lg = log.get_logger("conn.test")
    with caplog.at_level(logging.INFO, logger="conn.test"):
        lg.info("got %s", "planted-answer-123")
    assert "planted-answer-123" not in caplog.text and "[redacted]" in caplog.text
