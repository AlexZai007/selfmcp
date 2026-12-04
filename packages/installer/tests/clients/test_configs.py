"""Client config reading and safe edits (ARCH §13.5, §13.8)."""

from __future__ import annotations

import json

import pytest
import tomlkit

from selfmcp_installer.clients import configs as C
from selfmcp_installer.testing import materialize

pytestmark = pytest.mark.m5


@pytest.fixture(params=["macos", "windows"])
def fx(request, tmp_path):
    return materialize(request.param, tmp_path / "fx", images=False)


def test_entries_cover_every_migration_row(fx):
    got = {(e.client, e.scope, e.name) for e in C.all_entries(fx.os, fx.env)}
    assert got == {(m["client"], m["scope"], m["name"]) for m in fx.expected["migration"]}
    for f in C.entry_findings(fx.os, fx.env):
        assert f.kind == "mcp_entry" and f.sensitivity == "may_contain_secrets"
        assert "entry" not in f.public()


def test_windows_reads_both_desktop_configs(tmp_path):
    fx = materialize("windows", tmp_path / "w", images=False)
    sources = sorted(cf.source for cf in C.config_files("windows", fx.env)
                     if cf.client == "claude_desktop")
    assert sources == ["claude_desktop_config", "claude_desktop_msix"]


def _cf(fx, client):
    return next(cf for cf in C.config_files(fx.os, fx.env) if cf.client == client)


def test_edit_keeps_everything_else_and_never_removes_self(fx):
    cf = _cf(fx, "claude_code")
    C.edit(cf, lambda d: C.add_self_json(d, "https://hub.example.net/mcp"))
    C.edit(cf, lambda d: C.remove_entries(d, cf, ("memory", "self", "missing")))
    data = json.loads(cf.path.read_text())
    assert "memory" not in data["mcpServers"] and "self" in data["mcpServers"]
    assert data["numStartups"] == 12 and data["projects"]
    assert cf.path.read_text().endswith("\n")
    assert not C.edit(cf, lambda d: None)  # no change -> no write


def test_edit_refuses_a_file_changed_since_it_was_read(fx):
    cf = _cf(fx, "cursor")
    fp = C.fingerprint(cf.path)
    cf.path.write_text(cf.path.read_text() + " ")
    with pytest.raises(C.ConfigError, match="changed"):
        C.edit(cf, lambda d: C.add_self_json(d, "https://hub.example.net/mcp"),
               expect_fingerprint=fp)


def test_edit_refuses_a_concurrent_write(fx):
    cf = _cf(fx, "cursor")

    def change(d):
        cf.path.write_text("{}\n")  # the client wrote in between
        C.add_self_json(d, "https://hub.example.net/mcp")

    with pytest.raises(C.ConfigError, match="changed during"):
        C.edit(cf, change)
    assert json.loads(cf.path.read_text()) == {}


def test_unreadable_config_is_a_plain_error(fx):
    cf = _cf(fx, "cursor")
    cf.path.write_text("{not json")
    with pytest.raises(C.ConfigError, match="could not be read"):
        C.read_entries(cf)


def test_toml_self_and_headers(fx):
    cf = _cf(fx, "codex")
    C.edit(cf, lambda d: C.add_self_toml(d, "http://127.0.0.1:8765/mcp",
                                         headers={"Authorization": "Bearer x"}))
    doc = tomlkit.parse(cf.path.read_text())
    assert doc["mcp_servers"]["self"]["http_headers"]["Authorization"] == "Bearer x"
    assert C.has_self(cf, "http://127.0.0.1:8765/mcp") and not C.has_self(cf, "other")
    C.edit(cf, lambda d: C.remove_self(d, cf))
    assert not C.has_self(cf)


def test_bom_and_empty_files(tmp_path):
    p = tmp_path / "mcp.json"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps({"mcpServers": {"a": {"url": "u"}}}).encode())
    cf = C.ConfigFile("cursor", p, "json", "cursor_config", "cursor")
    assert [e.name for e in C.read_entries(cf)] == ["a"]
    p.write_text("")
    assert C.read_entries(cf) == []
