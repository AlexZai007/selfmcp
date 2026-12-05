"""Scanners against both synthetic homes (ARCH §13.5, §17.2). The Windows home runs on
every host through the env map; only the host checks in ``test_host`` touch the OS."""

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from selfmcp_installer.contracts import infer_entry
from selfmcp_installer.scan import FINDINGS_FILE, HostReader, ScanPhase, find_vaults, scan
from selfmcp_installer.scan.options import MEMORY_OFF, ScanOptions
from selfmcp_installer.scan.phase import CHOICES_FORM, DENIED_FORM
from selfmcp_installer.testing import FakeWizard, materialize, new_state

pytestmark = [pytest.mark.m5, pytest.mark.fixtures]


def _rels(fx, findings):
    return sorted(fx.rel(f.source_path) for f in findings)


def test_content_matches_expected(home):
    fx, _, res = home
    c = fx.expected["content"]
    assert _rels(fx, res.of("claude_md")) == [c["claude_md"]]
    assert _rels(fx, res.of("codex_agents_md")) == [c["codex_agents_md"]]
    # Claude Code memory is off by default (ADR 0103): reported, never read
    assert _rels(fx, res.of("claude_memory")) == []
    off = [f for f in res.of("excluded") if f.payload["reason"] == MEMORY_OFF]
    assert _rels(fx, off) == sorted(c["memory"])
    on = scan(fx.os, fx.env, reader=HostReader(os=fx.os, placeholder=fx.is_placeholder),
              options=ScanOptions(include_memory=True))
    assert _rels(fx, on.of("claude_memory")) == sorted(c["memory"])
    skills = {(f.payload["app"], f.payload["name"]) for f in res.of("claude_skill")}
    assert skills == {("claude_code", s) for s in c["skills"]} | {
        ("codex", s) for s in c["codex_skills"]}
    assert sorted(f.payload["name"] for f in res.of("claude_agent")) == c["agents"]
    assert sorted(f.payload["name"] for f in res.of("claude_command")) == c["commands"]
    for f in res.of("claude_skill"):
        assert f.payload["files"] and all(r.endswith("SKILL.md") for r in f.payload["files"])


def test_vaults_registry_icloud_and_onedrive(home):
    fx, _, res = home
    got = {f.payload["name"]: (fx.rel(f.source_path), f.payload["sync_root"],
                               f.payload["notes"]) for f in res.of("obsidian_vault")}
    want = {v["name"]: (v["path"], v["sync"], v["notes"]) for v in fx.expected["vaults"]}
    assert got == want
    assert len(res.of("obsidian_registry")) == 1
    notes = {f.payload["rel"] for f in res.of("note_file")}
    assert "vaults/Notes/Finance/Accounts.md" in notes and "vaults/Notes/Board.canvas" in notes
    assert not any("/.obsidian/" in r for r in notes)


def test_hard_excludes_reported_and_never_opened(home):
    fx, reader, res = home
    want = {(e["file"], e["source"]) for e in fx.expected["excluded"]}
    got = {(fx.rel(f.source_path), f.payload["reason"]) for f in res.of("excluded")
           if f.payload["reason"] != MEMORY_OFF}
    assert got == want
    excluded = {fx.path(e["file"]) for e in fx.expected["excluded"]}
    assert not excluded & set(reader.opened)
    content = [f for f in res.findings if f.kind != "excluded"]
    assert not {f.source_path for f in content} & excluded
    for f in res.of("claude_skill"):
        assert not {Path(p) for p in f.payload["paths"]} & excluded
    blob = json.dumps([f.payload for f in res.findings]) + "\n".join(res.public_lines())
    for p in fx.planted("excluded"):
        assert fx.values[p["id"]] not in blob


def test_transcripts_are_not_filter_or_upload_inputs(home):
    _fx, _, res = home
    rels = [f.payload.get("rel", "") for f in res.text_inputs()]
    rels += [r for f in res.of("claude_skill") for r in f.payload["files"]]
    assert not [r for r in rels if r.endswith(".jsonl")]
    assert not [r for r in rels if "/.selfmcp/" in r or r.startswith("home/.selfmcp")]


def test_project_mcp_json_read_only(home):
    fx, _, res = home
    (only,) = res.of("project_mcp_config")
    assert fx.rel(only.source_path) == fx.expected["read_only"][0]
    assert only.read_only and only.payload["servers"] == ["garden-tools"]
    # never an MCP entry to migrate
    assert "garden-tools" not in {f.payload["name"] for f in res.of("mcp_entry")}


def test_project_mcp_json_bytes_untouched(tmp_path):
    fx = materialize("macos", tmp_path / "fx", images=False)
    p = fx.path(fx.expected["read_only"][0])
    before = (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
    scan("macos", fx.env)
    assert (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns) == before


def test_mcp_entries_match_migration_rows(home):
    fx, _, res = home
    got = sorted((f.payload["client"], f.payload["scope"], f.payload["name"])
                 for f in res.of("mcp_entry"))
    want = sorted((m["client"], m["scope"], m["name"]) for m in fx.expected["migration"])
    assert got == want
    for f in res.of("mcp_entry"):
        assert f.sensitivity != "none" and "entry" not in f.public()
        infer_entry(f)  # every entry is inferable input (outcomes: WS-Migrate)
    desktop = {(f.payload["name"], f.payload["config"]) for f in res.of("mcp_entry")
               if f.payload["client"] == "claude_desktop"}
    msix = {m["name"] for m in fx.expected["migration"] if m.get("config") == "msix"}
    assert {n for n, cfg in desktop if cfg == "msix"} == msix
    proj = [f for f in res.of("mcp_entry") if f.payload["scope"] == "project"]
    assert proj and all(f.payload["project"].endswith("code/garden") for f in proj)


def test_cloud_placeholders_skipped_not_hydrated(home):
    fx, reader, res = home
    want = sorted(fx.expected.get("cloud_placeholders") or [])
    assert _rels(fx, res.of("cloud_placeholder")) == want
    assert not {fx.path(p) for p in want} & set(reader.opened)


def test_apps_and_public_lines(home):
    fx, _, res = home
    assert res.apps() == fx.expected["device_facts"]["apps"]
    text = "\n".join(res.public_lines())
    for v in [*fx.values.values(), *fx.bait.values()]:
        assert v not in text
    for line in res.public_lines():
        json.loads(line)
    s = res.summary()
    assert s.os == fx.os and s.counts["mcp_entry"] == len(fx.expected["migration"])
    assert s.permission_denied == 0 and not res.warnings


def test_permission_denied_is_a_finding_with_fix_not_fatal(tmp_path):
    for os_name in ("macos", "windows"):
        fx = materialize(os_name, tmp_path / os_name, images=False)
        notes = fx.path(fx.expected["vaults"][0]["path"])
        keys = notes / "Dev" / "Keys.md"
        settings = fx.home / ".claude" / "settings.json"
        rd = HostReader(os=os_name, denied=[notes / "Finance", keys, settings],
                        placeholder=fx.is_placeholder)
        res = scan(os_name, fx.env, reader=rd)
        denied = {fx.rel(f.source_path): f.payload["fix"] for f in res.of("permission_denied")}
        assert set(denied) == {fx.rel(notes / "Finance"), fx.rel(keys), fx.rel(settings)}
        word = "Full Disk Access" if os_name == "macos" else "Properties > Security"
        assert all(word in fix for fix in denied.values())
        assert len(res.of("mcp_entry")) == len(fx.expected["migration"])  # rest scanned
        rels = {f.payload["rel"] for f in res.of("note_file")}
        assert "vaults/Notes/Welcome.md" in rels
        assert not {r for r in rels if "/Finance/" in r or r.endswith("Keys.md")}


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0,
                    reason="POSIX permission bits; Windows ACLs run in Windows CI")
def test_real_permission_error(tmp_path):
    fx = materialize("macos", tmp_path / "fx", images=False)
    locked = fx.home / "Documents" / "Notes" / "Personal"
    locked.chmod(0)
    try:
        res = scan("macos", fx.env)
    finally:
        locked.chmod(0o755)
    assert [fx.rel(f.source_path) for f in res.of("permission_denied")] == [
        fx.rel(locked)]


def test_vault_dedupe_is_case_insensitive_and_find_more(tmp_path):
    fx = materialize("windows", tmp_path / "fx", images=False)
    notes = fx.path(fx.expected["vaults"][0]["path"])
    res = scan("windows", fx.env, reader=HostReader(os="windows"),
               extra_vaults=[Path(str(notes).upper()), notes])
    assert len(res.of("obsidian_vault")) == 2
    found = find_vaults([fx.home])
    assert {p.name for p in found} == {"Notes", "Journal"}


def test_codex_home_override_and_bad_configs(tmp_path):
    fx = materialize("macos", tmp_path / "fx", images=False)
    alt = tmp_path / "codex-alt"
    (fx.home / ".codex").rename(alt)
    (fx.home / ".cursor" / "mcp.json").write_text("{not json", encoding="utf-8")
    res = scan("macos", {**fx.env, "CODEX_HOME": str(alt)})
    codex = [f for f in res.of("mcp_entry") if f.payload["client"] == "codex"]
    assert {f.payload["name"] for f in codex} == {"git", "team-notes"}
    assert codex[0].payload["config_rel"] == "codex/config.toml"
    assert any("cursor" in w for w in res.warnings)
    assert not [f for f in res.of("mcp_entry") if f.payload["client"] == "cursor"]
    assert {f.payload["reason"] for f in res.of("excluded")} >= {"codex_sessions",
                                                                "codex_history"}


def test_empty_home_scans_clean(tmp_path):
    for os_name in ("macos", "windows"):
        env = {"HOME": str(tmp_path)} if os_name == "macos" else {"USERPROFILE": str(tmp_path)}
        res = scan(os_name, env)
        assert res.findings == [] and res.apps() == []


def test_scan_phase_rescan_then_continue(tmp_path):
    fx = materialize("windows", tmp_path / "fx", images=False)
    locked = fx.path(fx.expected["vaults"][0]["path"]) / "Personal"
    selfmcp = tmp_path / "selfmcp"
    phase = ScanPhase(fx.env, selfmcp, reader=lambda o: HostReader(
        os=o, denied=[locked], placeholder=fx.is_placeholder))
    ui = FakeWizard(answers={DENIED_FORM: [{"next": "rescan"}, {"next": "skip"}],
                             CHOICES_FORM: {}})
    state = new_state("windows")
    assert not phase.check(state)
    new = asyncio.run(phase.run(state, ui))
    assert [f.id for f in ui.asked] == [DENIED_FORM, DENIED_FORM, CHOICES_FORM]
    assert "Properties > Security" in (ui.asked[0].intro or "")
    assert new.scan is not None and new.scan.permission_denied == 1
    assert new.scan.counts["mcp_entry"] == len(fx.expected["migration"])
    lines = (selfmcp / FINDINGS_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(phase.last.findings)
    assert phase.check(new)
    for v in fx.values.values():
        assert v not in "\n".join(lines)


# ------------------------------------------------------------------ links, nesting

@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin rights on Windows")
def test_links_loop_escape_and_excluded_target(tmp_path):
    fx = materialize("macos", tmp_path / "fx", images=False)
    vault = fx.path("home/Documents/Notes")
    outside = fx.path("home/.ssh")
    outside.mkdir()
    (outside / "keys.md").write_text("private notes\n", encoding="utf-8")
    transcript = fx.path(fx.expected["excluded"][0]["file"])
    (vault / "loop").symlink_to(vault, target_is_directory=True)
    (vault / "Finance" / "back").symlink_to(vault / "Finance", target_is_directory=True)
    (vault / "sshlink").symlink_to(outside, target_is_directory=True)
    (vault / "transcript.md").symlink_to(transcript)
    (vault / "Alias").symlink_to(vault / "Dev", target_is_directory=True)  # stays inside
    reader = HostReader(os="macos")
    res = scan("macos", fx.env, reader=reader)
    notes = [f.payload["rel"] for f in res.of("note_file") if f.payload["vault"] == "Notes"]
    assert len(notes) == len(set(notes))
    assert not [r for r in notes if "/loop/" in r or "/back/" in r or "sshlink" in r]
    assert "vaults/Notes/transcript.md" not in notes
    assert transcript not in reader.opened and (outside / "keys.md") not in reader.opened
    want = {v["name"]: v["notes"] for v in fx.expected["vaults"]}
    (vf,) = [f for f in res.of("obsidian_vault") if f.payload["name"] == "Notes"]
    assert vf.payload["notes"] == want["Notes"]  # Alias/ is Dev/ again: walked once
    assert any("outside" in w and "sshlink" in w for w in res.warnings)
    assert any(f.payload["reason"] == "claude_transcripts"
               and f.source_path == vault / "transcript.md" for f in res.of("excluded"))


def test_nested_vault_is_walked_once(tmp_path):
    fx = materialize("macos", tmp_path / "fx", images=False)
    inner = fx.path("home/Documents/Notes/Inner")
    (inner / ".obsidian").mkdir(parents=True)
    (inner / "b.md").write_text("inner note\n", encoding="utf-8")
    res = scan("macos", fx.env, reader=HostReader(os="macos"), extra_vaults=[inner])
    rels = [f.payload["rel"] for f in res.of("note_file")]
    assert rels.count("vaults/Inner/b.md") == 1
    assert not [r for r in rels if r.startswith("vaults/Notes/Inner/")]
    vaults = {f.payload["name"]: f.payload for f in res.of("obsidian_vault")}
    assert vaults["Inner"]["rel"] == "vaults/Inner" and vaults["Inner"]["notes"] == 1
