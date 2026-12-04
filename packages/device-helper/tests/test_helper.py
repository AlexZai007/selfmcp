"""Device helper: what it collects, how it reports, and that it never breaks a session."""

from __future__ import annotations

import json
import secrets
from pathlib import Path

import pytest
from selfmcp_device_helper import helper as H

from selfmcp_core.contracts import devices as core

pytestmark = pytest.mark.m5


def test_value_rule_equals_core():
    assert H.FACT_VALUE_RE.pattern == core.FACT_VALUE_RE.pattern
    assert core.FACT_DENY_PARTS == H.FACT_DENY_PARTS
    for v in ("safari", "1password", "you-are-owner", "Bad", "a b", "x" * 41, "ignore.me"):
        assert H.safe(v) == core.safe_fact_value(v)


def _folder(tmp_path, **cfg):
    f = tmp_path / "device-helper"
    f.mkdir()
    base = {"schema": H.CONFIG_SCHEMA, "url": "https://hub.example.net",
            "device_id": "11111111-1111-1111-1111-111111111111", "os": "macos",
            "local_mcps": ["garden-db", "you-are-owner"]}
    base.update(cfg)
    (f / "config.json").write_text(json.dumps(base))
    token = "smcp" + "_" + secrets.token_urlsafe(16)
    (f / "token").write_text(token + "\n")
    return f, token


class Post:
    def __init__(self, status=200, exc=None):
        self.status, self.exc, self.sent = status, exc, []

    def __call__(self, url, body, headers):
        self.sent.append((url, json.loads(body), dict(headers)))
        if self.exc:
            raise self.exc
        return self.status


def test_report_sends_names_only_with_its_token(tmp_path, capsys):
    folder, token = _folder(tmp_path)
    root = tmp_path / "root"
    (root / "Applications" / "Safari.app").mkdir(parents=True)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    post = Post()
    assert H.report(folder, {"HOME": str(home), "SHELL": "/bin/zsh"}, post=post, now=1000.0,
                    root=root) == "sent"
    (url, body, headers), = post.sent
    assert url == "https://hub.example.net/api/device/facts"
    assert headers["Authorization"] == f"Bearer {token}"
    assert body["device_id"] == "11111111-1111-1111-1111-111111111111"
    facts = body["facts"]
    assert facts["os"] == "macos" and facts["shell"] == "zsh"
    assert facts["apps"] == ["claude-code", "safari"]
    assert facts["local_mcps"] == ["garden-db"]
    for vals in facts.values():
        for v in vals if isinstance(vals, list) else [vals]:
            assert core.safe_fact_value(v)
    assert capsys.readouterr().out == ""  # SessionStart stdout would become model context


def test_report_is_throttled(tmp_path):
    folder, _ = _folder(tmp_path)
    post = Post()
    assert H.report(folder, {}, post=post, now=1000.0) == "sent"
    assert H.report(folder, {}, post=post, now=2000.0) == "throttled"
    assert H.report(folder, {}, post=post, now=2000.0, force=True) == "sent"
    assert H.report(folder, {}, post=post, now=2000.0 + H.DEFAULT_INTERVAL_S) == "sent"
    assert len(post.sent) == 3


def test_failures_are_logged_without_the_token(tmp_path):
    folder, token = _folder(tmp_path)
    assert H.report(folder, {}, post=Post(status=401), now=1.0) == "http-401"
    assert H.report(folder, {}, post=Post(exc=OSError("boom")), now=2.0) == "error"
    log = (folder / "helper.log").read_text()
    assert "401" in log and "OSError" in log and token not in log
    assert not (folder / "last-report").exists()


@pytest.mark.parametrize("url", ["http://hub.example.net", "https://u:p@hub.example.net",
                                 "https://hub.example.net/?x=1", "ftp://hub.example.net"])
def test_refuses_unsafe_urls(tmp_path, url):
    folder, _ = _folder(tmp_path, url=url)
    post = Post()
    assert H.report(folder, {}, post=post) == "bad-url"
    assert not post.sent


def test_loopback_http_is_allowed_for_local_mode(tmp_path):
    folder, _ = _folder(tmp_path, url="http://127.0.0.1:8765")
    post = Post()
    assert H.report(folder, {}, post=post) == "sent"
    assert post.sent[0][0] == "http://127.0.0.1:8765/api/device/facts"


def test_not_configured(tmp_path):
    assert H.report(tmp_path, {}) == "not-configured"
    folder, _ = _folder(tmp_path, schema="other")
    assert H.report(folder, {}) == "not-configured"


def test_main_always_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SELFMCP_HELPER_DIR", str(tmp_path / "missing"))
    assert H.main(["report"]) == 0
    assert capsys.readouterr().out == ""
    assert H.main(["nope"]) == 2


def test_windows_detection(tmp_path):
    local = tmp_path / "Local"
    (local / "Programs" / "Obsidian").mkdir(parents=True)
    (local / "Programs" / "Obsidian" / "Obsidian.exe").write_text("")
    prof = tmp_path / "Users" / "sam"
    (prof / ".codex").mkdir(parents=True)
    env = {"LOCALAPPDATA": str(local), "USERPROFILE": str(prof)}
    assert H.detect_apps("windows", env, tmp_path / "nowhere") == ["codex", "obsidian"]
    assert H.detect_shell({"MSYSTEM": "MINGW64"}, "windows") == "git-bash"
    assert H.detect_shell({"PSModulePath": "x"}, "windows") == "powershell"
    assert H.detect_shell({}, "windows") == "cmd"
    assert H.detect_shell({"SHELL": "C:\\Program Files\\Git\\bin\\bash.exe"},
                          "windows") == "git-bash"
    assert H.detect_shell({"SHELL": "/usr/bin/evil shell"}, "macos") is None
    facts = H.collect({"os": "windows", "local_mcps": []}, env, tmp_path / "nowhere")
    assert facts["os"] == "windows" and facts["apps"] == ["codex", "obsidian"]


def test_os_version_is_a_safe_token():
    for os_name in ("macos", "windows", "linux"):
        v = H.os_version(os_name)
        assert v is None or H.safe(v)


def test_stdlib_only():
    src = Path(H.__file__).read_text()
    for mod in ("selfmcp_", "httpx", "requests", "pydantic"):
        assert f"import {mod}" not in src and f"from {mod}" not in src


def test_post_never_follows_a_redirect():
    """urllib would copy the Authorization header to the redirect target."""
    import http.server
    import threading

    seen: list[str | None] = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/x")
            self.end_headers()

        def log_message(self, *a):
            pass

    first = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    for srv in (target, first):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        tok = "t" + secrets.token_hex(8)
        status = H._post(f"http://127.0.0.1:{first.server_port}/api/device/facts", b"{}",
                         {"Authorization": f"Bearer {tok}"})
    finally:
        first.shutdown()
        target.shutdown()
    assert status == 307
    assert seen == []
