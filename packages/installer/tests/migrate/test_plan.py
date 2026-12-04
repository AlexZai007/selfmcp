"""Migration plan against the synthetic homes' ground truth (PLAN M5, ADR 0061 #9)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from wsmigrate_fakes import repo_catalog

from selfmcp_installer.clients.configs import entry_findings
from selfmcp_installer.contracts import Finding
from selfmcp_installer.migrate.plan import fact_name, plan_migration
from selfmcp_installer.migrate.unwrap import unwrap_cmd
from selfmcp_installer.testing import materialize

pytestmark = pytest.mark.m5


@pytest.fixture(scope="module")
def catalog():
    return repo_catalog()


@pytest.fixture(scope="module", params=["macos", "windows"])
def fx(request, tmp_path_factory):
    return materialize(request.param, tmp_path_factory.mktemp(request.param) / "fx",
                       images=False)


@pytest.fixture(scope="module")
def plan(fx, catalog):
    return plan_migration(entry_findings(fx.os, fx.env), catalog)


def _row_key(item):
    return item.client, item.scope, item.name


def test_every_row_matches_expected(fx, plan):
    rows = {(m["client"], m["scope"], m["name"]): m for m in fx.expected["migration"]}
    assert {_row_key(i) for i in plan.items} == set(rows)
    keys = {i.key: i for i in plan.items}
    for it in plan.items:
        m = rows[_row_key(it)]
        assert it.outcome == m["outcome"], m
        assert it.catalog_id == m.get("catalog_id"), m
        assert it.superseded_by == m.get("superseded_by"), m
        assert it.kept == m.get("kept", False) or it.scope == "project", m
        assert it.unwrapped == (m.get("unwrap") == "cmd"), m
        if "duplicate_of" in m:
            assert it.action == "duplicate", m
            assert it.duplicate_of == m["duplicate_of"], m
            assert keys[it.duplicate_of].action == "draft"
        elif m["outcome"] == "draft":
            assert it.action == "draft"
            assert sorted(s.slot for s in it.secrets) == sorted(m.get("secrets", [])), m


def test_drafts_offers_and_local_mcps(fx, plan):
    assert sorted(d.name for d in plan.drafts) == fx.expected["drafts"]
    assert list(plan.offered) == fx.expected["offered"]
    assert list(plan.local_mcps) == fx.expected["device_facts"]["local_mcps"]


def test_local_only_entries_stay_in_the_clients(fx, plan):
    kept = {(i.client, i.name) for i in plan.items if i.kept}
    expected = {(m["client"], m["name"]) for m in fx.expected["migration"] if m.get("kept")}
    assert kept == expected
    for client in plan.clients():
        removed = {n for names in plan.removals(client).values() for n in names}
        assert not removed & set(plan.kept(client))
        assert "self" not in removed


def test_no_secret_value_in_public_plan_or_drafts(fx, plan):
    text = json.dumps(plan.public()) + json.dumps([dict(d.manifest) for d in plan.drafts])
    values = [s.value.get_secret_value() for s in plan.vault_secrets()]
    assert values, "the fixture plants secrets in client entries"
    for v in values:
        assert v not in text
        assert v not in repr(plan)
    for pid in ("remote_url_key", "remote_bearer", "search_args_key", "codex_header_key",
                "telegram_api_hash"):
        assert fx.values[pid] not in text


def test_every_planted_entry_secret_reaches_the_vault_plan(fx, plan):
    values = {s.value.get_secret_value() for s in plan.vault_secrets()}
    for pid in ("remote_url_key", "search_args_key", "codex_header_key",
                "telegram_api_hash"):
        assert fx.values[pid] in values, pid
    assert any(fx.values["remote_bearer"] in v for v in values)


def test_vault_titles_are_generic(plan):
    for s in plan.vault_secrets():
        assert s.title.startswith("mcp/")
        assert s.value.get_secret_value() not in s.title


def _finding(name, entry, client="claude_code", scope="user", **extra):
    return Finding("mcp_entry", Path("/tmp/cfg.json"), "macos",
                   {"client": client, "name": name, "scope": scope, "entry": entry, **extra},
                   "may_contain_secrets")


def _remote(key):
    return {"type": "http", "url": f"https://mcp.example.com/mcp?api_key={key}"}


def test_duplicate_with_a_different_secret_is_its_own_draft(catalog):
    a, b = "k" + "x" * 30, "k" + "y" * 30
    plan = plan_migration([_finding("one", _remote(a)),
                           _finding("two", _remote(b), client="cursor", scope="cursor")],
                          catalog)
    assert [i.action for i in plan.items] == ["draft", "draft"]
    assert len({d.draft_id for d in plan.drafts}) == 2
    same = plan_migration([_finding("one", _remote(a)),
                           _finding("two", _remote(a), client="cursor", scope="cursor")],
                          catalog)
    assert [i.action for i in same.items] == ["draft", "duplicate"]


def test_project_entries_are_never_removed(catalog):
    f = _finding("mem", {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"]},
                 scope="project", project="/work/app")
    plan = plan_migration([f], catalog)
    (it,) = plan.items
    assert it.action == "draft" and it.kept
    assert plan.removals("claude_code") == {}
    assert it.key == "claude_code/project:/work/app/mem"


def test_self_entry_is_ignored(catalog):
    plan = plan_migration([_finding("self", {"url": "https://hub.example.net/mcp"})], catalog)
    assert plan.items == () and plan.drafts == ()


def test_non_entry_findings_are_ignored(catalog):
    f = Finding("claude_md", Path("/tmp/CLAUDE.md"), "macos")
    assert plan_migration([f], catalog).items == ()


@pytest.mark.parametrize("entry,expected", [
    ({"command": "cmd", "args": ["/c", "npx", "-y", "pkg"]}, ("npx", ["-y", "pkg"])),
    ({"command": "CMD.EXE", "args": ["/C", "uvx", "mcp-server-time"]},
     ("uvx", ["mcp-server-time"])),
    ({"command": "C:\\Windows\\System32\\cmd.exe", "args": ["/c", "npx", "pkg"]},
     ("npx", ["pkg"])),
    ({"command": "cmd /c npx -y pkg"}, ("npx", ["-y", "pkg"])),
])
def test_unwrap_cmd(entry, expected):
    out, changed = unwrap_cmd(entry)
    assert changed and (out["command"], out["args"]) == expected


@pytest.mark.parametrize("entry", [
    {"command": "cmd", "args": ["/k", "npx", "pkg"]},
    {"command": "cmd", "args": ["/c", "npx", "pkg", "&&", "calc"]},
    {"command": "cmd", "args": ["/c"]},
    {"command": "powershell", "args": ["-Command", "npx pkg"]},
    {"command": "npx", "args": ["pkg"]},
    {"url": "https://example.com/mcp"},
])
def test_unwrap_leaves_everything_else(entry):
    out, changed = unwrap_cmd(entry)
    assert not changed and out == entry


def test_nested_shell_stays_rejected(catalog):
    f = _finding("x", {"command": "cmd", "args": ["/c", "bash", "-c", "npx pkg"]})
    (it,) = plan_migration([f], catalog).items
    assert it.outcome == "rejected" and it.kept and it.unwrapped


@pytest.mark.parametrize("name,fact", [
    ("local-files", "local-files"), ("My Files", "my-files"), ("Screen_Helper", "screen_helper"),
    ("you-are-owner", None), ("ignore.rules", None), ("---", None), ("x" * 60, "x" * 40),
])
def test_fact_name(name, fact):
    assert fact_name(name) == fact


def test_source_key_ignores_query_trailing_slash_and_host_case(catalog):
    plan = plan_migration([_finding("a", {"url": "https://MCP.example.com/mcp/?x=1"}),
                           _finding("b", {"url": "https://mcp.example.com/mcp"},
                                    client="cursor", scope="cursor")], catalog)
    assert [i.action for i in plan.items] == ["draft", "duplicate"]
    assert len(plan.drafts) == 1 and plan.drafts[0].sources == ("claude_code/a", "cursor/b")
