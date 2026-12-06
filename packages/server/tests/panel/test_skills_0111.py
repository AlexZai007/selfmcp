"""ADR 0111: the Skills screen as a manager. List with search data, on/off, the skill page
(file tree, SKILL.md as fields, other files as text), save errors keep the owner's text,
history + restore, delete to Recently deleted and back, duplicate, export, import, and
every screen made of table strings plus marked data."""

from __future__ import annotations

import io
import re
import shutil
import zipfile
from pathlib import Path

import pytest

from selfmcp_server.devices.applies import Applicability
from selfmcp_server.modules.skills import DiskSkillStore, surfaces
from selfmcp_server.panel.i18n import load_strings

from .conftest import SAME_ORIGIN, Env, flash_of
from .test_strings import _LETTER, _MARK, marker_strings, visible

pytestmark = [pytest.mark.panel, pytest.mark.skills]
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def write(root: Path, name: str, desc: str = "Qz does the weekly review. Use on Fridays.",
          body: str = "1. Qz step\n", files: dict[str, str] | None = None) -> None:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n{body}",
                                encoding="utf-8")
    for rel, text in (files or {}).items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(text, encoding="utf-8")


@pytest.fixture
async def sk(owner: Env, tmp_path: Path) -> tuple[Env, DiskSkillStore, Path]:
    root = tmp_path / "skills"
    write(root, "weekly-review", files={"references/checklist.md": "# Qz list\n"})
    write(root, "qz-post", desc="Qz writes a post in my style.")
    (root / "Broken_One").mkdir(parents=True)
    (root / "Broken_One" / "SKILL.md").write_text("Qz no header\n", encoding="utf-8")
    store = DiskSkillStore(root, Applicability(), min_rescan_s=0)
    owner.deps.skills = store
    return owner, store, root


async def test_empty_state_explains_and_offers_both_ways(owner: Env, tmp_path: Path) -> None:
    owner.deps.skills = DiskSkillStore(tmp_path / "none", Applicability(), min_rescan_s=0)
    r = await owner.get("/panel/skills")
    assert r.status_code == 200
    for text in ("No skills yet", "New skill", "Import", "What is a skill",
                 "/mcp__self__&lt;name&gt;", "get_skill"):
        assert text in r.text
    owner.deps.skills = None
    r = await owner.get("/panel/skills")
    assert r.status_code == 200 and "not available" in r.text


async def test_list_rows_toggle_and_filter(sk: tuple[Env, DiskSkillStore, Path]) -> None:
    env, store, _ = sk
    for _ in range(2):
        await surfaces.get_skill(store, "weekly-review", None)
    r = await env.get("/panel/skills")
    assert r.status_code == 200
    html = r.text
    assert 'href="/panel/skills/weekly-review"' in html and "Needs fixing" in html
    assert "Qz does the weekly review" in html and "Used 2 times" in html
    assert "2 files" in html and "Copied from your computer" in html
    assert 'data-filter="sk-row"' in html
    r = await env.post("/panel/skills/weekly-review/enabled", {"on": "0", "back": "/panel/skills"})
    assert r.status_code == 303 and flash_of(r) == "skill_off"
    assert [s.name for s in await store.list()] == ["qz-post"]
    off = (await env.get("/panel/skills?show=off")).text
    assert "weekly-review" in off and "qz-post" not in off
    fix = (await env.get("/panel/skills?show=fix")).text
    assert "Broken_One" in fix and "weekly-review" not in fix
    # a foreign "back" never redirects off the Skills screen
    r = await env.post("/panel/skills/weekly-review/enabled", {"on": "1",
                                                               "back": "https://evil.test/"})
    assert r.headers["location"].startswith("/panel/skills/weekly-review")


async def test_skill_page_tree_fields_and_save(sk: tuple[Env, DiskSkillStore, Path]) -> None:
    env, store, root = sk
    r = await env.get("/panel/skills/weekly-review")
    assert r.status_code == 200
    html = r.text
    assert html.index(">SKILL.md<") < html.index(">checklist.md<")  # SKILL.md first
    assert 'name="description"' in html and "tells the AI when to use it" in html
    assert "/mcp__self__weekly-review" in html and 'get_skill("weekly-review")' in html
    r = await env.post("/panel/skills/weekly-review/save", {
        "mode": "fields", "name": "weekly-review", "description": "Qz new description.",
        "extra": "", "body": "Qz new body\r\n"})
    assert r.status_code == 303 and flash_of(r) == "skill_saved"
    doc = await store.get("weekly-review")
    assert doc is not None and doc.skill.description == "Qz new description."
    assert doc.body.strip() == "Qz new body" and "\r" not in doc.body
    # an invalid save: 400, nothing written, the owner's text is still in the form
    r = await env.post("/panel/skills/weekly-review/save", {
        "mode": "fields", "name": "weekly-review", "description": "", "extra": "",
        "body": "Qz unsaved text"})
    assert r.status_code == 400 and "Qz unsaved text" in r.text and "Not saved" in r.text
    assert (await store.get("weekly-review")).body.strip() == "Qz new body"  # type: ignore[union-attr]
    # rename through the name field
    r = await env.post("/panel/skills/weekly-review/save", {
        "mode": "fields", "name": "friday-review", "description": "Qz d.", "extra": "",
        "body": "b"})
    assert r.headers["location"].startswith("/panel/skills/friday-review")
    assert (root / "friday-review" / "references" / "checklist.md").is_file()


async def test_broken_skill_opens_in_plain_file_mode(sk: tuple[Env, DiskSkillStore, Path]) -> None:
    env, store, _ = sk
    r = await env.get("/panel/skills/Broken_One")
    assert r.status_code == 200 and 'name="raw"' in r.text and "Qz no header" in r.text
    assert "AI cannot use this skill" in r.text
    r = await env.post("/panel/skills/Broken_One/save", {
        "mode": "raw", "name": "Broken_One",
        "raw": "---\nname: Broken_One\ndescription: d\n---\nx"})
    # the folder name was not valid: saving makes it one (my_skill -> my-skill)
    assert r.status_code == 303 and r.headers["location"].startswith("/panel/skills/broken-one")
    assert [s.name for s in await store.list()] == ["broken-one", "qz-post", "weekly-review"]
    assert (await env.get("/panel/skills/nope")).status_code == 404


async def test_files_add_edit_rename_delete_restore(sk: tuple[Env, DiskSkillStore, Path]
                                                    ) -> None:
    env, _, root = sk
    r = await env.post("/panel/skills/qz-post/file/add", {"path": "examples/one.md"})
    assert flash_of(r) == "skill_file_added" and "file=examples%2Fone.md" in r.headers["location"]
    page = (await env.get("/panel/skills/qz-post?file=examples/one.md")).text
    assert 'name="text"' in page and 'data-md-tabs="md-file"' in page
    r = await env.post("/panel/skills/qz-post/file/save", {"path": "examples/one.md",
                                                           "text": "Qz example"})
    assert flash_of(r) == "skill_file_saved"
    assert (root / "qz-post" / "examples" / "one.md").read_text() == "Qz example"
    r = await env.post("/panel/skills/qz-post/file/rename", {"path": "examples/one.md",
                                                             "new": "ex/one.md"})
    assert flash_of(r) == "skill_file_renamed"
    r = await env.post("/panel/skills/qz-post/file/add", {"path": "../x.md"})
    assert flash_of(r) == "skill_failed"
    assert "may not start with a dot" in (await env.get(r.headers["location"])).text
    r = await env.post("/panel/skills/qz-post/file/delete", {"path": "ex/one.md"})
    assert flash_of(r) == "skill_file_deleted"
    assert not (root / "qz-post" / "ex" / "one.md").exists()
    listing = (await env.get("/panel/skills")).text
    assert "Recently deleted" in listing
    tid = re.search(r"/panel/skills/\+trash/([0-9a-f-]+)/restore", listing)
    assert tid
    r = await env.post(f"/panel/skills/+trash/{tid.group(1)}/restore")
    assert flash_of(r) == "skill_restored"
    assert (root / "qz-post" / "ex" / "one.md").read_text() == "Qz example"


async def test_delete_asks_first_then_restores(sk: tuple[Env, DiskSkillStore, Path]) -> None:
    env, store, root = sk
    ask = await env.get("/panel/skills/qz-post/delete")
    assert ask.status_code == 200 and "Restore" in ask.text and (root / "qz-post").exists()
    r = await env.post("/panel/skills/qz-post/delete")
    assert r.headers["location"].startswith("/panel/skills?") and flash_of(r) == "skill_deleted"
    assert "qz-post" not in [s.name for s in await store.list()]
    listing = (await env.get("/panel/skills")).text
    tid = re.search(r"/panel/skills/\+trash/([0-9a-f-]+)/restore", listing)
    assert tid
    r = await env.post(f"/panel/skills/+trash/{tid.group(1)}/restore")
    assert r.headers["location"].startswith("/panel/skills/qz-post")
    assert "qz-post" in [s.name for s in await store.list()]


async def test_duplicate_export_import(sk: tuple[Env, DiskSkillStore, Path]) -> None:
    env, store, _ = sk
    r = await env.post("/panel/skills/qz-post/duplicate")
    assert r.headers["location"].startswith("/panel/skills/qz-post-copy")
    z = await env.get("/panel/skills/qz-post/export.zip")
    assert z.status_code == 200 and z.headers["content-type"] == "application/zip"
    assert "attachment" in z.headers["content-disposition"]
    assert zipfile.ZipFile(io.BytesIO(z.content)).namelist() == ["qz-post/SKILL.md"]
    # import the zip back under a new name (multipart upload)
    body = {"csrf": env.csrf, "how": "zip", "name": "qz-again"}
    r = await env.client.post("/panel/skills/+import", data=body, headers=SAME_ORIGIN,
                              files={"files": ("qz.zip", z.content, "application/zip")})
    assert r.status_code == 303 and flash_of(r) == "skills_imported", r.text
    assert (await store.get("qz-again")) is not None
    # same name again: shown as skipped with the reason, nothing overwritten
    body["name"] = ""
    r = await env.client.post("/panel/skills/+import", data=body, headers=SAME_ORIGIN,
                              files={"files": ("qz.zip", z.content, "application/zip")})
    assert r.status_code == 400 and "already exists" in r.text
    # pasted text
    r = await env.post("/panel/skills/+import", {
        "how": "text", "name": "", "text": "---\nname: Qz_Pasted\ndescription: d\n---\nx"})
    assert r.headers["location"].startswith("/panel/skills/qz-pasted")
    # a folder pick sends relative paths as file names
    r = await env.client.post("/panel/skills/+import", headers=SAME_ORIGIN,
                              data={"csrf": env.csrf, "how": "folder", "name": ""},
                              files=[("files", ("qzf/SKILL.md",
                                                b"---\nname: qzf\ndescription: d\n---\n")),
                                     ("files", ("qzf/ref.md", b"r"))])
    assert r.status_code == 303 and (await store.get("qzf")) is not None
    bad = await env.post("/panel/skills/+import", {"how": "text", "text": " "})
    assert bad.status_code == 400 and "Paste the text" in bad.text


async def test_new_skill_and_preview(sk: tuple[Env, DiskSkillStore, Path]) -> None:
    env, store, _ = sk
    page = await env.get("/panel/skills/+new")
    assert page.status_code == 200 and "Create skill" in page.text
    r = await env.post("/panel/skills/+new", {"name": "profile", "description": "d",
                                              "body": "Qz keep me"})
    assert r.status_code == 400 and "reserved" in r.text and "Qz keep me" in r.text
    r = await env.post("/panel/skills/+new", {"name": "qz-new", "description": "Qz d.",
                                              "body": "# Steps\n"})
    assert flash_of(r) == "skill_created"
    assert (await store.get("qz-new")) is not None
    pv = await env.post("/panel/skills/+preview", {"text": "# Qz\n<script>x</script>"})
    assert pv.status_code == 200 and "<h1>Qz</h1>" in pv.text and "<script>" not in pv.text
    nocsrf = await env.post("/panel/skills/+preview", {"text": "x"}, csrf="0" * 64)
    assert nocsrf.status_code == 403


@needs_git
async def test_history_shows_changes_and_restores(sk: tuple[Env, DiskSkillStore, Path]) -> None:
    env, store, _ = sk
    await env.post("/panel/skills/qz-post/save", {
        "mode": "fields", "name": "qz-post", "description": "Qz second.", "extra": "",
        "body": "b"})
    hist = await env.get("/panel/skills/qz-post?tab=history")
    assert hist.status_code == 200 and "qz-post: edited SKILL.md" in hist.text
    shas = re.findall(r'name="sha" value="([0-9a-f]{40})"', hist.text)
    assert shas  # the first version can be restored
    diff = await env.get(f"/panel/skills/qz-post?tab=history&sha={shas[0]}")
    assert "Changes in" in diff.text
    r = await env.post("/panel/skills/qz-post/restore", {"sha": shas[-1]})
    assert flash_of(r) == "skill_version_restored"
    doc = await store.get("qz-post")
    assert doc is not None and doc.skill.description == "Qz writes a post in my style."


async def test_skill_screens_use_table_strings_only(sk: tuple[Env, DiskSkillStore, Path]
                                                    ) -> None:
    env, _, _ = sk
    await env.post("/panel/skills/qz-post/file/add", {"path": "notes.txt"})
    await env.post("/panel/skills/qz-post/file/delete", {"path": "notes.txt"})
    paths = ["/panel/skills", "/panel/skills?show=fix", "/panel/skills/weekly-review",
             "/panel/skills/weekly-review?file=references/checklist.md",
             "/panel/skills/weekly-review?tab=history", "/panel/skills/Broken_One",
             "/panel/skills/weekly-review/delete", "/panel/skills/+new",
             "/panel/skills/+import"]
    for path in paths:
        r = await env.get(path)
        assert r.status_code == 200, path
        assert not [s for s in visible(r.text) if "Qz" in s], path
    env.panel.strings = marker_strings()
    try:
        for path in paths:
            r = await env.get(path)
            leftovers = [s for s in (_MARK.sub("", v) for v in visible(r.text))
                         if _LETTER.search(s)]
            assert not leftovers, f"{path}: {leftovers}"
    finally:
        env.panel.strings = load_strings("en")
