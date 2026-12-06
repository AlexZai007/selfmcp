"""``SkillAdmin`` (ADR 0111): the owner's Skills screen on disk. On/off hides a skill from
every client, every change is a commit, deletes go to ``.trash/`` and come back, imports
make names valid, the editor keeps the front matter it did not change."""

from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path

import pytest

from selfmcp_server.devices.applies import Applicability
from selfmcp_server.modules.skills import DiskSkillStore, surfaces
from selfmcp_server.modules.skills.manage import (
    SkillAdmin,
    SkillAdminError,
    group_upload,
    normalize_name,
    read_zip,
    set_front_name,
)

from .conftest import write_skill

pytestmark = [pytest.mark.m4, pytest.mark.skills]
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def make(root: Path) -> tuple[DiskSkillStore, SkillAdmin]:
    store = DiskSkillStore(root, Applicability(), min_rescan_s=0)
    return store, SkillAdmin(store)


async def test_switching_off_hides_from_clients_but_not_from_the_owner(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "weekly", "name: weekly\ndescription: Weekly review. On Fridays.")
    write_skill(root, "Bad_Name", "name: Bad_Name\ndescription: x")
    store, admin = make(root)
    await admin.set_enabled("weekly", False)
    assert [s.name for s in await store.list()] == []
    found, _, _ = await surfaces.get_skill(store, "weekly", None)
    assert not found
    rows = {e.name: e for e in await admin.entries()}
    assert rows["weekly"].enabled is False and rows["weekly"].valid
    assert rows["weekly"].description == "Weekly review. On Fridays."
    assert not rows["Bad_Name"].valid and rows["Bad_Name"].problem
    await admin.set_enabled("weekly", True)
    assert [s.name for s in await store.list()] == ["weekly"]


async def test_use_count_from_get_skill(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "weekly", "name: weekly\ndescription: Weekly review.")
    store, admin = make(root)
    for _ in range(3):
        assert (await surfaces.get_skill(store, "weekly", None))[0]
    e = await admin.entry("weekly")
    assert e.uses == 3 and e.last_used is not None


async def test_save_keeps_front_matter_when_only_the_body_changes(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "w", "name: w\ndescription: 'Quoted: yes'\n# a comment\ntrigger: Fri")
    store, admin = make(root)
    form = await admin.form("w")
    assert form.description == "Quoted: yes" and "trigger: Fri" in form.extra
    await admin.save_skill_md("w", new_name="w", description=form.description,
                              extra=form.extra, body="New\r\nbody\r\n")
    raw = (root / "w" / "SKILL.md").read_text(encoding="utf-8")
    assert "# a comment" in raw and raw.endswith("\nNew\nbody\n") and "\r" not in raw
    # a changed description rewrites the block; other settings stay
    await admin.save_skill_md("w", new_name="w", description="Use it on Fridays.",
                              extra=form.extra, body="New\n")
    doc = await store.get("w")
    assert doc is not None and doc.skill.description == "Use it on Fridays."
    assert doc.skill.trigger == "Fri"


async def test_invalid_save_never_reaches_disk_and_rename_moves_folder(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "w", "name: w\ndescription: d")
    _, admin = make(root)
    before = (root / "w" / "SKILL.md").read_bytes()
    with pytest.raises(SkillAdminError, match="description"):
        await admin.save_skill_md("w", new_name="w", description="", extra="", body="x")
    with pytest.raises(SkillAdminError, match="reserved"):
        await admin.save_skill_md("w", new_name="profile", description="d", extra="", body="")
    with pytest.raises(SkillAdminError, match="YAML"):
        await admin.save_skill_md("w", new_name="w", description="d", extra="a: [", body="")
    assert (root / "w" / "SKILL.md").read_bytes() == before
    await admin.set_enabled("w", False)
    assert await admin.save_skill_md("w", new_name="w2", description="d", extra="",
                                     body="b") == "w2"
    assert not (root / "w").exists() and (root / "w2" / "SKILL.md").is_file()
    assert (await admin.entry("w2")).enabled is False  # on/off follows the rename


async def test_raw_save_fixes_a_broken_skill(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    (root / "broken").mkdir(parents=True)
    (root / "broken" / "SKILL.md").write_text("no front matter\n", encoding="utf-8")
    store, admin = make(root)
    form = await admin.form("broken")
    assert not form.parsed and form.raw == "no front matter\n"
    await admin.save_skill_md("broken", new_name="broken", description="", extra="",
                              body="", raw="---\nname: broken\ndescription: Fixed.\n---\nok\n")
    assert [s.name for s in await store.list()] == ["broken"]


@needs_git
async def test_files_history_and_restore(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "w", "name: w\ndescription: first", files={"ref/a.md": "A\n"})
    store, admin = make(root)
    await admin.add_file("w", "notes.txt", b"hello")
    await admin.save_file("w", "notes.txt", "hello again")
    await admin.rename_file("w", "ref/a.md", "docs/a.md")
    assert not (root / "w" / "ref").exists()
    with pytest.raises(SkillAdminError):
        await admin.delete_file("w", "SKILL.md")
    with pytest.raises(SkillAdminError):
        await admin.add_file("w", "../escape.md")
    with pytest.raises(SkillAdminError):
        await admin.add_file("w", ".hidden")
    await admin.save_skill_md("w", new_name="w", description="second", extra="", body="b")
    changes = await admin.history("w")
    messages = [c.message for c in changes]
    assert messages[0] == "w: edited SKILL.md" and "w: added notes.txt" in messages
    first = changes[-1]  # "Skills history started" holds the installer's version
    assert "SKILL.md" in first.files
    diff = await admin.change_diff("w", changes[0].sha)
    assert "+description: second" in diff
    await admin.restore_version("w", first.sha)
    doc = await store.get("w")
    assert doc is not None and doc.skill.description == "first"
    assert sorted(f.path for f in (await admin.entry("w")).files) == ["SKILL.md", "ref/a.md"]
    # outside changes get their own commit before the next panel change
    (root / "w" / "extra.md").write_text("x", encoding="utf-8")
    await admin.add_file("w", "y.md")
    assert [c.message for c in await admin.history("w")][:2] == [
        "w: added y.md", "Changes made outside the panel"]


@needs_git
async def test_delete_goes_to_trash_and_comes_back(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "w", "name: w\ndescription: d", files={"a.md": "A"})
    store, admin = make(root)
    tid = await admin.delete_file("w", "a.md")
    assert not (root / "w" / "a.md").exists()
    assert await admin.restore_trash(tid) == "w"
    assert (root / "w" / "a.md").read_text(encoding="utf-8") == "A"
    await admin.set_enabled("w", False)
    tid = await admin.delete("w")
    assert not (root / "w").exists() and await store.list() == []
    trash = await admin.trash()
    assert trash[0].id == tid and trash[0].kind == "skill" and trash[0].skill == "w"
    # the name was taken meanwhile: it comes back under a free name
    write_skill(root, "w", "name: w\ndescription: other")
    back = await admin.restore_trash(tid)
    assert back == "w-2"
    assert {s.name for s in await store.list()} == {"w", "w-2"}
    assert (await admin.entry("w-2")).origin.kind == "restored"


async def test_duplicate_export_import(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    write_skill(root, "w", "name: w\ndescription: d", files={"ref/a.md": "A"})
    store, admin = make(root)
    assert await admin.duplicate("w") == "w-copy"
    assert await admin.duplicate("w") == "w-copy-2"
    copy = await store.get("w-copy")
    assert copy is not None and (await admin.entry("w-copy")).origin.source == "w"
    data = await admin.export_zip("w")
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert sorted(names) == ["w/SKILL.md", "w/ref/a.md"]
    # importing the same zip again: the name is taken, so it is skipped with a reason
    res = await admin.import_skills(group_upload(read_zip(data)), kind="import_zip")
    assert res.imported == [] and res.skipped[0][0] == "w"
    res = await admin.import_skills(group_upload(read_zip(data)), kind="import_zip",
                                    rename="w-imported")
    assert res.imported == ["w-imported"]
    assert (await store.get("w-imported")) is not None
    assert (root / "w-imported" / "ref" / "a.md").is_file()


async def test_import_folder_upload_and_paste(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    store, admin = make(root)
    files = [("My_Skill/SKILL.md", b"---\nname: My_Skill\ndescription: Do it.\n---\nSteps\n"),
             ("My_Skill/ref/x.md", b"x"), ("My_Skill/.DS_Store", b"junk"),
             ("__MACOSX/My_Skill/._SKILL.md", b"junk"),
             ("Other/SKILL.md", b"---\nname: other\ndescription: Two.\n---\n")]
    res = await admin.import_skills(group_upload(files), kind="import_folder")
    assert sorted(res.imported) == ["my-skill", "other"]
    doc = await store.get("my-skill")
    assert doc is not None and doc.body.strip() == "Steps"
    assert not (root / "my-skill" / ".DS_Store").exists()
    pasted = [("", {"SKILL.md": b"Just some instructions."})]
    with pytest.raises(SkillAdminError):
        await admin.import_skills([], kind="import_text")
    res = await admin.import_skills(pasted, kind="import_text", rename="pasted")
    assert res.imported == ["pasted"]
    e = await admin.entry("pasted")
    assert not e.valid and "description" in e.problem.lower()  # flagged, fixable in editor


def test_zip_safety_and_names() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("s/SKILL.md", "---\nname: s\ndescription: d\n---\n")
        zf.writestr("s/../../evil.md", "x")
        info = zipfile.ZipInfo("s/link")
        info.external_attr = 0o120777 << 16
        zf.writestr(info, "/etc/passwd")
    groups = group_upload(read_zip(buf.getvalue()))
    assert groups == [("s", {"SKILL.md": b"---\nname: s\ndescription: d\n---\n"})]
    with pytest.raises(SkillAdminError):
        read_zip(b"not a zip")
    assert normalize_name("  My Great_Skill!! ") == "my-great-skill"
    assert normalize_name("profile") == "profile-skill"
    assert set_front_name("---\nname: a\ndescription: d\n---\nB", "b") == \
        "---\nname: b\ndescription: d\n---\nB"
