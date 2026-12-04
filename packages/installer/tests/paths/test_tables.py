"""Path tables skeleton (ARCH §13.5, ADR 0061). Both tables run on any host."""

from pathlib import Path

import pytest

from selfmcp_installer.paths import (
    HARD_EXCLUDES,
    MACOS,
    TABLES,
    WINDOWS,
    PathsError,
    bases,
    excluded_by,
    fixture_env,
    resolve,
    sync_root_of,
)

pytestmark = pytest.mark.m5

SOURCES = {"obsidian_registry", "obsidian_icloud", "claude_md", "claude_skills",
           "claude_agents", "claude_commands", "claude_memory", "claude_code_config",
           "claude_settings", "claude_desktop_config", "cursor_config", "codex_config",
           "codex_agents_md", "codex_skills"}


@pytest.mark.parametrize("os_name", ["macos", "windows"])
def test_every_arch_source_is_in_the_table(os_name):
    ids = [s.source for s in TABLES[os_name]]
    assert set(ids) >= SOURCES
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("spec", [*MACOS, *WINDOWS, *HARD_EXCLUDES["macos"],
                                  *HARD_EXCLUDES["windows"]], ids=lambda s: s.source)
def test_patterns_are_relative_posix(spec):
    assert not spec.pattern.startswith("/") and "\\" not in spec.pattern
    assert ".." not in spec.pattern.split("/")


def test_macos_uses_home_and_windows_never_does():
    assert {s.base for s in MACOS} <= {"HOME", "CODEX_HOME"}
    assert "HOME" not in {s.base for s in WINDOWS}
    assert {s.source for s in WINDOWS if s.verify} == {"obsidian_icloud",
                                                         "claude_desktop_msix"}


def test_bases_defaults_and_overrides(tmp_path):
    b = bases("windows", {"USERPROFILE": str(tmp_path)})
    assert b["APPDATA"] == tmp_path / "AppData" / "Roaming"
    assert b["CODEX_HOME"] == tmp_path / ".codex"
    assert "OneDrive" not in b
    b = bases("macos", {"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / "cx")})
    assert b["CODEX_HOME"] == tmp_path / "cx"
    with pytest.raises(PathsError):
        bases("windows", {"HOME": str(tmp_path)})


def test_resolve_ignores_os_environ(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/nonexistent-home")
    (tmp_path / ".cursor").mkdir()
    (tmp_path / ".cursor" / "mcp.json").write_text("{}")
    r = {x.spec.source: x for x in resolve("macos", fixture_env("macos", tmp_path))}
    assert r["cursor_config"].matches() == [tmp_path / ".cursor" / "mcp.json"]
    assert r["claude_md"].matches() == []


@pytest.mark.parametrize(("os_name", "rel", "source"), [
    ("macos", ".claude/projects/-a-b/x.jsonl", "claude_transcripts"),
    ("macos", ".claude/projects/-a-b/sub/y.jsonl", "claude_transcripts"),
    ("macos", ".codex/sessions/2026/01/01/r.jsonl", "codex_sessions"),
    ("macos", ".codex/history.jsonl", "codex_history"),
    ("windows", ".selfmcp/install.log", "selfmcp_dir"),
    ("windows", ".selfmcp", "selfmcp_dir"),
    ("windows", ".Claude/Projects/p/T.JSONL", "claude_transcripts"),
    ("macos", ".claude/projects/-a-b/memory/MEMORY.md", None),
    ("macos", ".claude/CLAUDE.md", None),
    ("macos", "Documents/notes.jsonl", None),
])
def test_hard_excludes(tmp_path, os_name, rel, source):
    env = fixture_env(os_name, tmp_path)
    hit = excluded_by(tmp_path.joinpath(*rel.split("/")), os_name, env)
    assert (hit.source if hit else None) == source


def test_sync_roots(tmp_path):
    mac = fixture_env("macos", tmp_path)
    icloud = tmp_path / "Library" / "Mobile Documents" / "iCloud~md~obsidian" / "Documents"
    assert sync_root_of(icloud / "J" / "a.md", "macos", mac) == "icloud"
    assert sync_root_of(tmp_path / "Library" / "CloudStorage" / "OneDrive-Personal" / "x",
                        "macos", mac) == "onedrive"
    assert sync_root_of(tmp_path / "Documents" / "a.md", "macos", mac) is None
    win = fixture_env("windows", tmp_path, onedrive=tmp_path / "OneDrive")
    assert sync_root_of(tmp_path / "OneDrive" / "Documents" / "a.md", "windows",
                        win) == "onedrive"
    assert sync_root_of(tmp_path / "Documents" / "a.md", "windows", win) is None
    assert sync_root_of(Path("/elsewhere/a.md"), "windows", win) is None
