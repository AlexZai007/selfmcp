"""Regression tests for the WS5 review: case aliases, rollback, history and log leaks."""

import logging
from pathlib import Path

import pytest

from selfmcp_server.modules.notes import paths as paths_mod
from selfmcp_server.modules.notes.index import MemoryNoteIndex
from selfmcp_server.modules.notes.paths import PathError, PathValidator
from selfmcp_server.modules.notes.service import NotesError, NotesService

from .conftest import git, write_perms

OWNER_GIT = ("-c", "user.name=Owner", "-c", "user.email=owner@example.invalid")


def case_insensitive(path: Path) -> bool:
    probe = path / "CaseProbe"
    probe.mkdir()
    try:
        return (path / "caseprobe").exists()
    finally:
        probe.rmdir()


def owner_commit(root: Path, message: str) -> None:
    git(root, "add", "-A")
    git(root, *OWNER_GIT, "commit", "-q", "-m", message)


async def expect(code: str, coro) -> NotesError:
    with pytest.raises(NotesError) as e:
        await coro
    assert e.value.code == code, e.value
    return e.value


# ------------------------------------------------------------ case aliases
@pytest.mark.parametrize("variant", ["private", "PRIVATE", "pRiVaTe"])
async def test_case_variants_of_hidden_folder(svc, notes_root, ctx, variant):
    (notes_root / "Private").mkdir()
    (notes_root / "Private" / "diary.md").write_text("otter secret")
    p = ctx.principal
    await expect("not_found", svc.read(p, f"{variant}/diary.md"))
    await expect("not_found", svc.read(p, f"{variant}/DIARY.md"))
    await expect("not_found", svc.list(p, variant))
    await expect("not_found", svc.history(p, f"{variant}/diary.md"))
    await expect("permission_denied", svc.write(ctx, f"{variant}/diary.md", "x", "replace"))
    await expect("permission_denied", svc.write(ctx, f"{variant}/new.md", "x", "create"))
    await expect("not_found", svc.move(ctx, f"{variant}/diary.md", "AI/out.md"))
    assert (await svc.search(p, "otter", folder=variant))["hits"] == []
    assert (notes_root / "Private" / "diary.md").read_text() == "otter secret"


async def test_case_variant_cannot_skip_deeper_rule(notes_root, ctx):
    write_perms(notes_root, "default: {read: all, write: none}\nrules:\n"
                "  - {path: \"Work/\", write: all}\n"
                "  - {path: \"Work/Secret/\", read: none, write: none}\n")
    (notes_root / "Work" / "Secret").mkdir(parents=True)
    (notes_root / "Work" / "Secret" / "plan.md").write_text("hidden plan")
    s = NotesService(notes_root, MemoryNoteIndex())
    await s.start()
    for path in ("Work/secret/plan.md", "work/SECRET/plan.md"):
        await expect("permission_denied", s.write(ctx, path, "overwritten", "replace"))
        await expect("not_found", s.read(ctx.principal, path))
    assert (notes_root / "Work" / "Secret" / "plan.md").read_text() == "hidden plan"


async def test_stored_spelling_is_used(svc, notes_root, ctx):
    if not case_insensitive(notes_root):
        pytest.skip("needs a case-insensitive filesystem")
    await svc.write(ctx, "AI/Note.md", "one\n", "create")
    r = await svc.write(ctx, "ai/note.md", "two\n", "append")
    assert r["path"] == "AI/Note.md"
    assert git(notes_root, "ls-files", "AI").split() == ["AI/Note.md"]
    assert (await svc.read(ctx.principal, "ai/NOTE"))["path"] == "AI/Note.md"


def test_alias_name_rejected(tmp_path, monkeypatch):
    (tmp_path / "Real").mkdir()
    v = PathValidator(tmp_path)
    assert v.canonical("Real/x.md") == "Real/x.md"
    # Simulate a Windows 8.3 short name: the OS opens it, no directory entry spells it.
    monkeypatch.setattr(paths_mod.os.path, "lexists", lambda p: True)
    with pytest.raises(PathError):
        v.canonical("REAL~1/x.md")


# ------------------------------------------------------------ rollback keeps user data
def lock_index(root: Path) -> Path:
    lock = root / ".git" / "index.lock"
    lock.write_text("")
    return lock


async def test_move_untracked_note(svc, notes_root, ctx):
    (notes_root / "AI").mkdir(exist_ok=True)
    (notes_root / "AI" / "untracked.md").write_text("only copy")
    r = await svc.move(ctx, "AI/untracked.md", "AI/moved.md")
    assert r["note_commit"]
    assert (notes_root / "AI" / "moved.md").read_text() == "only copy"
    assert "AI/moved.md" in git(notes_root, "ls-files")


async def test_failed_replace_keeps_untracked_original(svc, notes_root, ctx):
    (notes_root / "AI").mkdir(exist_ok=True)
    (notes_root / "AI" / "u.md").write_text("original")
    lock = lock_index(notes_root)
    try:
        await expect("git_error", svc.write(ctx, "AI/u.md", "new", "replace"))
        await expect("git_error", svc.write(ctx, "AI/fresh.md", "new", "create"))
        await expect("git_error", svc.move(ctx, "AI/u.md", "AI/v.md"))
    finally:
        lock.unlink()
    assert (notes_root / "AI" / "u.md").read_text() == "original"
    assert not (notes_root / "AI" / "fresh.md").exists()
    assert not (notes_root / "AI" / "v.md").exists()


async def test_failed_write_keeps_uncommitted_owner_edit(svc, notes_root, ctx):
    await svc.write(ctx, "AI/t.md", "committed\n", "create")
    (notes_root / "AI" / "t.md").write_text("owner edit\n")
    lock = lock_index(notes_root)
    try:
        await expect("git_error", svc.write(ctx, "AI/t.md", "more\n", "append"))
    finally:
        lock.unlink()
    assert (notes_root / "AI" / "t.md").read_text() == "owner edit\n"


# ------------------------------------------------------------ history filtering
async def test_history_hides_commits_of_hidden_subfolder(notes_root, ctx):
    write_perms(notes_root, "default: {read: all, write: none}\nrules:\n"
                "  - {path: \"Work/\", write: all}\n"
                "  - {path: \"Work/Secret/\", read: none, write: none}\n")
    s = NotesService(notes_root, MemoryNoteIndex())
    await s.start()
    await s.write(ctx, "Work/a.md", "visible\n", "create")
    (notes_root / "Work" / "Secret").mkdir()
    (notes_root / "Work" / "Secret" / "s.md").write_text("salary")
    owner_commit(notes_root, "Add Salary negotiation with Acme")
    (notes_root / "Work" / "b.md").write_text("b")
    (notes_root / "Work" / "Secret" / "t.md").write_text("t")
    owner_commit(notes_root, "Mixed commit about Acme")
    hist = await s.history(ctx.principal, "Work")
    messages = [c["message"] for c in hist["commits"]]
    assert all("Acme" not in m and "Secret" not in m for m in messages)
    assert messages[0] == "(hidden)" and len(messages) == 2


async def test_history_of_folder_visible_through_deeper_rule(notes_root, ctx):
    write_perms(notes_root, "default: {read: all, write: none}\nrules:\n"
                "  - {path: \"Private/\", read: none, write: none}\n"
                "  - {path: \"Private/Shared/\", read: all}\n")
    s = NotesService(notes_root, MemoryNoteIndex())
    await s.start()
    (notes_root / "Private" / "Shared").mkdir(parents=True)
    (notes_root / "Private" / "diary.md").write_text("d")
    owner_commit(notes_root, "Diary entry")
    (notes_root / "Private" / "Shared" / "ok.md").write_text("ok")
    owner_commit(notes_root, "Shared note")
    hist = await s.history(ctx.principal, "Private")
    assert [c["message"] for c in hist["commits"]] == ["Shared note"]


# ------------------------------------------------------------ no existence oracle
async def test_hidden_and_missing_paths_answer_alike(svc, notes_root, ctx):
    (notes_root / "Private" / "sub").mkdir(parents=True)
    (notes_root / "Private" / "noext").write_text("x")
    p = ctx.principal
    for call in (svc.read, svc.history):
        for path in ("Private/sub", "Private/noext", "Private/nope", "private/sub"):
            err = await expect("not_found", call(p, path))
            assert err.message == f"note not found: {path}"
    err = await expect("not_found", svc.list(p, "private/sub"))
    assert err.message == "folder not found: private/sub"


# ------------------------------------------------------------ logs carry no note text
class _DBError(Exception):
    def __init__(self, params: str) -> None:
        super().__init__(f"duplicate key [parameters: {params}]")
        self.orig = type("Orig", (), {"sqlstate": "23505"})()


class LeakyIndex(MemoryNoteIndex):
    async def update(self, changes, head, marker):  # type: ignore[override]
        raise _DBError(" ".join(d.body for d in changes.values() if d))

    async def search(self, query, *, folder="", limit=20):  # type: ignore[override]
        raise _DBError(query)


async def test_index_errors_do_not_log_note_text(notes_root, ctx, caplog):
    caplog.set_level(logging.DEBUG)
    s = NotesService(notes_root, LeakyIndex())
    await s.start()
    await s.write(ctx, "AI/secret.md", "pelican-body-text", "create")
    await expect("search_unavailable", s.search(ctx.principal, "osprey-query-word"))
    text = caplog.text + "".join(str(r.exc_info) for r in caplog.records)
    assert "pelican-body-text" not in text and "osprey-query-word" not in text
    assert "23505" in caplog.text



def test_atomic_write_takes_names_near_the_limit(tmp_path):
    # 248 bytes of Cyrillic: ".<name>.selfmcp-tmp" passed 255 and the import failed (2026-12-06)
    name = "Идея" * 30 + ".md"
    assert 240 < len(name.encode()) <= 255
    NotesService._atomic_write(tmp_path / name, "text")
    assert (tmp_path / name).read_text() == "text"
    assert [p.name for p in tmp_path.iterdir()] == [name]


async def test_import_that_the_disk_refuses_is_a_plain_reason(svc, notes_root, monkeypatch):
    import errno
    import os

    def full_disk(src, dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", full_disk)
    err = await expect("invalid_path", svc.import_file("In/a.md", b"x", author="A <a@b.c>",
                                                       message="m"))
    assert "disk is full" in err.message
    assert not [p for p in notes_root.rglob("*") if ".selfmcp-" in p.name]  # temp removed
