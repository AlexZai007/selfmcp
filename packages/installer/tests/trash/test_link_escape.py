"""Links out of a content root (ADR 0069): a symlinked skill folder, memory folder or
agents subfolder is uploaded as ``upload_only`` and never offered for, or moved to, the
Trash; a whole content root that is a link (dotfiles) still counts as inside."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from wsmigrate_fakes import FolderTrash

from selfmcp_installer.paths.content import contained, outside_reason, under
from selfmcp_installer.scan import HostReader, scan
from selfmcp_installer.scan.options import ScanOptions
from selfmcp_installer.testing import materialize
from selfmcp_installer.trash.groups import (
    GroupItem,
    UploadedFile,
    build_groups,
    group_of,
    sha256_file,
)
from selfmcp_installer.trash.mover import Mover
from selfmcp_installer.trash.recycle import MacTrashProbe

pytestmark = [pytest.mark.m5,
              pytest.mark.skipif(sys.platform == "win32",
                                 reason="symlinks need admin rights on Windows")]


@pytest.fixture(params=["macos", "windows"])
def fx(request, tmp_path):
    return materialize(request.param, tmp_path / "fx", images=False)


def _outside_skill(tmp_path: Path, name: str = "linked-skill") -> Path:
    d = tmp_path / "dotfiles" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("# Linked skill\nkept in a dotfiles checkout\n")
    return d


def _record(p: Path, rel: str, *, upload_only: bool = False) -> UploadedFile:
    h = sha256_file(p)
    return UploadedFile(p, rel, h, h, h, upload_only)


def _mover(fx, tmp_path, trash):
    return Mover(fx.os, fx.env, fx.home / ".selfmcp", MacTrashProbe(), trash)


def test_symlinked_skill_folder_is_upload_only_and_never_trashed(fx, tmp_path):
    target = _outside_skill(tmp_path)
    link = fx.home / ".claude" / "skills" / "linked-skill"
    link.symlink_to(target, target_is_directory=True)
    f = link / "SKILL.md"

    res = scan(fx.os, fx.env, reader=HostReader(os=fx.os, placeholder=fx.is_placeholder))
    skills = {s.payload["name"]: s for s in res.of("claude_skill")}
    assert skills["linked-skill"].payload.get("upload_only") is True
    assert skills["linked-skill"].public()["upload_only"] is True
    assert not any(s.payload.get("upload_only") for n, s in skills.items()
                   if n != "linked-skill")
    assert any("linked-skill" in w and "never moved" in w for w in res.warnings)

    # the manifest flag alone keeps it out, and so does the real-path check without it
    for flagged in (True, False):
        up = [_record(f, "home/.claude/skills/linked-skill/SKILL.md", upload_only=flagged)]
        assert build_groups(up, fx.os, fx.env, {}) == []
    assert group_of(f, fx.os, fx.env, {}) is None
    assert outside_reason(f, fx.home / ".claude" / "skills", fx.os, fx.env) is not None

    # forced through the mover with the root it claims: refused, the target stays
    trash = FolderTrash(tmp_path / "T")
    item = GroupItem(f, f.stat().st_size, sha256_file(f), True, None,
                     fx.home / ".claude" / "skills")
    rep = _mover(fx, tmp_path, trash).move("claude-skills", [item])
    assert rep.moved == [] and "outside" in rep.skipped[0][1]
    assert trash.sent == [] and (target / "SKILL.md").is_file()


def test_link_inside_a_skill_to_another_folder_is_refused(fx, tmp_path):
    target = _outside_skill(tmp_path, "elsewhere")
    sub = fx.home / ".claude" / "agents" / "shared"
    sub.symlink_to(target, target_is_directory=True)
    f = sub / "SKILL.md"
    assert group_of(f, fx.os, fx.env, {}) is None
    trash = FolderTrash(tmp_path / "T")
    rep = _mover(fx, tmp_path, trash).move(
        "claude-agents", [GroupItem(f, 1, sha256_file(f), True, None,
                                    fx.home / ".claude" / "agents")])
    assert rep.moved == [] and trash.sent == [] and f.resolve().is_file()


def test_a_whole_root_linked_to_dotfiles_still_counts(fx, tmp_path):
    skills = fx.home / ".claude" / "skills"
    real = tmp_path / "dotfiles" / "claude-skills"
    real.parent.mkdir(parents=True)
    skills.rename(real)
    skills.symlink_to(real, target_is_directory=True)
    files = sorted(p for p in skills.rglob("*") if p.is_file())
    assert files
    for p in files:
        assert group_of(p, fx.os, fx.env, {}) == ("claude-skills", "Claude Code skills")
    res = scan(fx.os, fx.env, reader=HostReader(os=fx.os, placeholder=fx.is_placeholder))
    assert not any(s.payload.get("upload_only") for s in res.of("claude_skill"))


def test_projects_outside_memory_are_refused_by_real_path(fx, tmp_path):
    projects = fx.home / ".claude" / "projects"
    notes = projects / "p" / "notes"
    notes.mkdir(parents=True)
    (notes / "SKILL.md").write_text("not memory\n")
    skills = fx.home / ".claude" / "skills"
    (skills / "sneaky").symlink_to(notes, target_is_directory=True)
    f = skills / "sneaky" / "SKILL.md"
    assert group_of(f, fx.os, fx.env, {}) is None
    # a whole skills root that resolves into projects/ (not memory) is refused too
    skills.rename(tmp_path / "old-skills")
    skills.symlink_to(notes, target_is_directory=True)
    assert contained(skills / "SKILL.md", fx.os, fx.env, {}) is None
    assert "memory" in (outside_reason(skills / "SKILL.md", skills, fx.os, fx.env) or "")
    assert group_of(projects / "p" / "notes" / "SKILL.md", fx.os, fx.env, {}) is None


def test_memory_folder_linked_out_is_refused(fx, tmp_path):
    target = tmp_path / "elsewhere-memory"
    target.mkdir()
    (target / "m.md").write_text("memory kept elsewhere\n")
    mem = fx.home / ".claude" / "projects" / "q" / "memory"
    mem.parent.mkdir(parents=True)
    mem.symlink_to(target, target_is_directory=True)
    assert group_of(mem / "m.md", fx.os, fx.env, {}) is None
    res = scan(fx.os, fx.env, reader=HostReader(os=fx.os, placeholder=fx.is_placeholder),
               options=ScanOptions(include_memory=True))
    (m,) = [x for x in res.of("claude_memory") if x.source_path == mem / "m.md"]
    assert m.payload.get("upload_only") is True


def test_item_without_root_or_vault_list_is_kept(fx, tmp_path):
    p = fx.home / "random.md"
    p.write_text("not content\n")
    trash = FolderTrash(tmp_path / "T")
    rep = _mover(fx, tmp_path, trash).move("x", [GroupItem(p, 1, sha256_file(p), True)])
    assert rep.skipped[0][1] == "not inside a known content folder"
    # a root that does not hold the path is refused as well
    rep = _mover(fx, tmp_path, trash).move(
        "x", [GroupItem(p, 1, sha256_file(p), True, None, fx.home / ".claude")])
    assert rep.skipped[0][1] == "not inside a known content folder"
    assert trash.sent == [] and p.exists()


def _vaults(fx):
    return {v["name"]: fx.path(v["path"]) for v in fx.expected["vaults"]}


def test_claude_md_linked_to_settings_is_never_grouped_nor_uploaded(fx, tmp_path):
    """A single-file root must resolve to that very file: CLAUDE.md linked to the
    sibling settings.json (client env values) is neither uploaded nor offered."""
    claude = fx.home / ".claude"
    md = claude / "CLAUDE.md"
    md.unlink()
    md.symlink_to(claude / "settings.json")
    assert group_of(md, fx.os, fx.env, {}) is None
    assert "config" in (outside_reason(md, md, fx.os, fx.env) or "")
    # even with the folder as the claimed root, the real name is a config name
    assert outside_reason(md, claude, fx.os, fx.env) is not None
    res = scan(fx.os, fx.env, reader=HostReader(os=fx.os, placeholder=fx.is_placeholder))
    assert res.of("claude_md") == []
    assert any("CLAUDE.md" in w and "config" in w for w in res.warnings)
    trash = FolderTrash(tmp_path / "T")
    rep = _mover(fx, tmp_path, trash).move(
        "claude-md", [GroupItem(md, 1, sha256_file(md), True, None, md)])
    assert rep.moved == [] and trash.sent == [] and (claude / "settings.json").is_file()


def test_claude_md_linked_to_another_markdown_file_is_upload_only(fx, tmp_path):
    other = fx.home / ".claude" / "notes.md"
    other.write_text("# kept beside CLAUDE.md\n")
    md = fx.home / ".claude" / "CLAUDE.md"
    md.unlink()
    md.symlink_to(other)
    assert group_of(md, fx.os, fx.env, {}) is None
    res = scan(fx.os, fx.env, reader=HostReader(os=fx.os, placeholder=fx.is_placeholder))
    (f,) = res.of("claude_md")
    assert f.payload.get("upload_only") is True


def test_folder_link_into_the_vault_settings_is_not_content(fx, tmp_path):
    vaults = _vaults(fx)
    vault = vaults["Notes"]
    cfg = vault / "cfg"
    cfg.symlink_to(vault / ".obsidian", target_is_directory=True)
    files = sorted(p for p in cfg.iterdir() if p.is_file())
    assert files
    for p in files:
        assert group_of(p, fx.os, fx.env, vaults) is None
        assert "Obsidian" in (outside_reason(p, vault, fx.os, fx.env) or "")
    trash = FolderTrash(tmp_path / "T")
    m = _mover(fx, tmp_path, trash)
    m.vaults = vaults
    rep = m.move("obsidian-notes", [GroupItem(p, 1, sha256_file(p), True, None, vault)
                                    for p in files])
    assert rep.moved == [] and trash.sent == []
    res = scan(fx.os, fx.env, reader=HostReader(os=fx.os, placeholder=fx.is_placeholder))
    notes = {f.payload["rel"] for f in res.of("note_file")}
    assert notes and not any("/cfg/" in r or "/.obsidian/" in r for r in notes)


def test_a_forged_broad_root_is_never_trusted(fx, tmp_path):
    p = fx.home / "random.md"
    p.write_text("not content\n")
    trash = FolderTrash(tmp_path / "T")
    for root in (Path("/"), fx.home):
        rep = _mover(fx, tmp_path, trash).move(
            "x", [GroupItem(p, 1, sha256_file(p), True, None, root)])
        assert rep.skipped[0][1] == "not inside a known content folder"
    # a real skill file whose item claims a different root is refused as well
    skill = next(q for q in (fx.home / ".claude" / "skills").rglob("*") if q.is_file())
    rep = _mover(fx, tmp_path, trash).move(
        "claude-skills", [GroupItem(skill, 1, sha256_file(skill), True, None, fx.home)])
    assert rep.moved == [] and trash.sent == [] and p.exists() and skill.exists()


def test_under_rejects_empty_roots_and_can_compare_case():
    assert not under(Path("/etc/passwd"), Path("/"))
    assert not under(Path("C:\\x\\y"), Path("C:\\"))
    assert under(Path("/a/Skills/x"), Path("/a/skills"))
    assert not under(Path("/a/Skills/x"), Path("/a/skills"), fold=False)
    assert under(Path("/a/skills/x"), Path("/a/skills"), fold=False)
