import asyncio
import os

import pytest

from selfmcp_core.testing.fakes import call_context, principal
from selfmcp_server.modules.notes.index import MemoryNoteIndex
from selfmcp_server.modules.notes.service import NotesError, NotesService

from .conftest import git


def commit_count(root) -> int:
    return int(git(root, "rev-list", "--count", "HEAD").strip())


async def test_repo_initialized(svc, notes_root):
    assert (notes_root / ".git").is_dir()
    assert commit_count(notes_root) == 1
    assert ".selfmcp/" in (notes_root / ".git" / "info" / "exclude").read_text()
    assert git(notes_root, "status", "--porcelain") == ""  # permissions file untracked


async def test_each_write_is_one_commit_with_author(svc, notes_root, ctx):
    before = commit_count(notes_root)
    r = await svc.write(ctx, "AI/idea", "# Idea\nhello\n", "create")
    assert r["path"] == "AI/idea.md" and len(r["note_commit"]) == 40
    assert commit_count(notes_root) == before + 1
    author = git(notes_root, "log", "-1", "--format=%an <%ae>").strip()
    # F10/IMP-5: from the credential, never the client label ("Laptop Claude")
    assert author == "owner via unverified client on unknown device <noreply@selfmcp.invalid>"
    assert git(notes_root, "log", "-1", "--format=%cn").strip() == "SelfMCP"
    msg = git(notes_root, "log", "-1", "--format=%s").strip()
    # the family is self-chosen here (unverified), so the subject does not repeat it
    assert msg == "notes_write: AI/idea.md (unverified, call c_abc)"
    assert git(notes_root, "rev-parse", "HEAD").strip() == r["note_commit"]
    files = git(notes_root, "show", "--name-only", "--format=", "HEAD").split()
    assert files == ["AI/idea.md"]

    for mode, content in (("append", "more"), ("replace", "new body\n")):
        r = await svc.write(ctx, "AI/idea.md", content, mode)
        assert r["changed"]
        before += 1
    r = await svc.write(ctx, "AI/idea.md", "brand", "patch", old_text="new")
    assert (notes_root / "AI/idea.md").read_text() == "brand body\n"
    assert commit_count(notes_root) == before + 2


async def test_commit_subject_names_verified_family_only(svc, notes_root):
    p = principal(family="claude-code", client_verified=True)
    await svc.write(call_context(p, call_id="c_v"), "AI/v.md", "x", "create")
    msg = git(notes_root, "log", "-1", "--format=%s").strip()
    assert msg == "notes_write: AI/v.md (claude-code, call c_v)"
    q = principal(family="codex", client_verified=False)
    await svc.write(call_context(q, call_id="c_u"), "AI/u.md", "x", "create")
    msg = git(notes_root, "log", "-1", "--format=%s").strip()
    assert msg == "notes_write: AI/u.md (unverified, call c_u)"
    assert "codex" not in msg


async def test_noop_write_makes_no_commit(svc, notes_root, ctx):
    await svc.write(ctx, "AI/a.md", "same", "create")
    n = commit_count(notes_root)
    r = await svc.write(ctx, "AI/a.md", "same", "replace")
    assert r == {"path": "AI/a.md", "mode": "replace", "changed": False, "note_commit": None}
    assert commit_count(notes_root) == n


async def test_write_modes_errors(svc, ctx):
    await svc.write(ctx, "AI/a.md", "x y x", "create")
    with pytest.raises(NotesError) as e:
        await svc.write(ctx, "AI/a.md", "again", "create")
    assert e.value.code == "already_exists"
    with pytest.raises(NotesError) as e:
        await svc.write(ctx, "AI/missing.md", "x", "replace")
    assert e.value.code == "not_found"
    with pytest.raises(NotesError) as e:
        await svc.write(ctx, "AI/a.md", "z", "patch", old_text="x")
    assert e.value.code == "patch_mismatch"
    with pytest.raises(NotesError) as e:
        await svc.write(ctx, "AI/a.md", "z", "bogus")
    assert e.value.code == "invalid_argument"
    with pytest.raises(NotesError) as e:
        await svc.write(ctx, "AI/pic.png", "z", "create")
    assert e.value.code == "invalid_path"
    with pytest.raises(NotesError) as e:
        await svc.write(ctx, "AI/big.md", "x" * 1_000_001, "create")
    assert e.value.code == "too_large"


async def test_revert_restores_content(svc, notes_root, ctx):
    await svc.write(ctx, "AI/n.md", "v1\n", "create")
    r2 = await svc.write(ctx, "AI/n.md", "v2 by AI\n", "replace")
    hist = await svc.history(ctx.principal, "AI/n.md")
    assert hist["commits"][0]["sha"] == r2["note_commit"]
    rv = await svc.revert(ctx, r2["note_commit"][:10])
    assert rv["changed"] and rv["paths"] == ["AI/n.md"]
    assert (notes_root / "AI/n.md").read_text() == "v1\n"
    msg = git(notes_root, "log", "-1", "--format=%s").strip()
    assert msg.startswith("notes_revert: " + r2["note_commit"][:12])
    # the revert itself is searchable state
    hits = await svc.search(ctx.principal, "v1")
    assert [h["path"] for h in hits["hits"]] == ["AI/n.md"]


async def test_revert_conflict_and_bad_input(svc, notes_root, ctx):
    r1 = await svc.write(ctx, "AI/c.md", "line\n", "create")
    await svc.write(ctx, "AI/c.md", "changed later\n", "replace")
    head = git(notes_root, "rev-parse", "HEAD").strip()
    # reverting the creation conflicts with the later edit -> clean refusal
    with pytest.raises(NotesError) as e:
        await svc.revert(ctx, r1["note_commit"])
    assert e.value.code == "conflict"
    assert git(notes_root, "rev-parse", "HEAD").strip() == head
    assert git(notes_root, "status", "--porcelain") == ""
    for bad in ("zzz", "HEAD~1", "--all"):
        with pytest.raises(NotesError):
            await svc.revert(ctx, bad)
    root_sha = git(notes_root, "rev-list", "--max-parents=0", "HEAD").strip()
    with pytest.raises(NotesError) as e:
        await svc.revert(ctx, root_sha)
    assert e.value.code == "invalid_argument"


async def test_revert_denied_outside_writable(svc, notes_root, ctx):
    (notes_root / "Owner.md").write_text("mine")
    git(notes_root, "add", "Owner.md")
    git(notes_root, "-c", "user.name=o", "-c", "user.email=o@example.invalid",
        "commit", "-qm", "owner edit")
    sha = git(notes_root, "rev-parse", "HEAD").strip()
    with pytest.raises(NotesError) as e:
        await svc.revert(ctx, sha)
    assert e.value.code == "permission_denied"


@pytest.mark.parametrize("bad", ["../x.md", ".git/config", "CON.md", "a:b.md",
                                 "AI/../Private/x.md", ".selfmcp/permissions.yaml",
                                 "AI/.git/hooks/pre-commit"])
async def test_bad_paths_rejected_everywhere(svc, ctx, bad):
    for call in (svc.write(ctx, bad, "x", "create"), svc.read(ctx.principal, bad),
                 svc.history(ctx.principal, bad), svc.move(ctx, "AI/a.md", bad)):
        with pytest.raises(NotesError) as e:
            await call
        assert e.value.code == "invalid_path"


async def test_symlink_escape_rejected(svc, notes_root, tmp_path, ctx):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "s.md").write_text("secret outside")
    (notes_root / "AI").mkdir(exist_ok=True)
    try:
        os.symlink(outside, notes_root / "AI" / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    with pytest.raises(NotesError) as e:
        await svc.read(ctx.principal, "AI/link/s.md")
    assert e.value.code == "invalid_path"
    with pytest.raises(NotesError) as e:
        await svc.write(ctx, "AI/link/new.md", "x", "create")
    assert e.value.code == "invalid_path"
    assert not (outside / "new.md").exists()
    listing = await svc.list(ctx.principal, "AI")
    assert listing["entries"] == []
    await svc.reindex()
    assert (await svc.search(ctx.principal, "secret outside"))["hits"] == []


async def test_private_invisible(svc, notes_root, ctx):
    (notes_root / "Private").mkdir()
    (notes_root / "Private" / "diary.md").write_text("zebra secret words")
    (notes_root / "Public.md").write_text("zebra public words")
    await svc.reindex()
    hits = (await svc.search(ctx.principal, "zebra"))["hits"]
    assert [h["path"] for h in hits] == ["Public.md"]
    assert (await svc.search(ctx.principal, "zebra", folder="Private"))["hits"] == []
    for call in (svc.read(ctx.principal, "Private/diary.md"),
                 svc.history(ctx.principal, "Private/diary.md"),
                 svc.list(ctx.principal, "Private")):
        with pytest.raises(NotesError) as e:
            await call
        assert e.value.code == "not_found"
    # same answer as a note that does not exist
    with pytest.raises(NotesError) as e:
        await svc.read(ctx.principal, "Private/nothing.md")
    assert e.value.code == "not_found"
    root = await svc.list(ctx.principal)
    assert "Private/" not in [x["path"] for x in root["entries"]]
    with pytest.raises(NotesError) as e:
        await svc.write(ctx, "Private/new.md", "x", "create")
    assert e.value.code == "permission_denied"
    # the index never holds it
    idx = svc.index
    assert isinstance(idx, MemoryNoteIndex)
    assert "Private/diary.md" not in idx._chunks


async def test_append_only_folder(svc, notes_root, ctx):
    r = await svc.write(ctx, "Inbox/todo.md", "- a\n", "create")
    assert r["changed"]
    await svc.write(ctx, "Inbox/todo.md", "- b", "append")
    assert (notes_root / "Inbox/todo.md").read_text() == "- a\n- b"
    await svc.write(ctx, "Inbox/todo.md", "- c", "append")
    assert (notes_root / "Inbox/todo.md").read_text() == "- a\n- b\n- c"
    for mode, extra in (("replace", {}), ("patch", {"old_text": "- a"})):
        with pytest.raises(NotesError) as e:
            await svc.write(ctx, "Inbox/todo.md", "gone", mode, **extra)
        assert e.value.code == "append_only"
    with pytest.raises(NotesError) as e:
        await svc.move(ctx, "Inbox/todo.md", "AI/todo.md")
    assert e.value.code == "append_only"
    sha = git(notes_root, "rev-parse", "HEAD").strip()
    with pytest.raises(NotesError):
        await svc.revert(ctx, sha)
    assert (notes_root / "Inbox/todo.md").read_text() == "- a\n- b\n- c"


async def test_default_folder_not_writable_and_family_lists(svc, ctx):
    with pytest.raises(NotesError) as e:
        await svc.write(ctx, "root.md", "x", "create")
    assert e.value.code == "permission_denied" and "AI/ (all)" in e.value.message
    with pytest.raises(NotesError):
        await svc.write(ctx, "Work/w.md", "x", "create")
    codex = call_context(principal(family="codex", label="codex box", client_verified=True))
    r = await svc.write(codex, "Work/w.md", "x", "create")
    assert r["changed"]


async def test_guest_and_scopes_denied(svc):
    guest = principal()
    guest = type(guest)(**{**guest.__dict__, "kind": "guest"})
    with pytest.raises(NotesError) as e:
        await svc.read(guest, "AI/x.md")
    assert e.value.code == "permission_denied"
    ro = principal(scopes=frozenset({"notes:read"}))
    with pytest.raises(NotesError) as e:
        await svc.write(call_context(ro), "AI/x.md", "x", "create")
    assert e.value.code == "insufficient_scope"
    assert (await svc.list(ro))["entries"] == []


async def test_sensitive_flag(svc, ctx):
    await svc.write(ctx, "Health/bp.md", "pressure log", "create")
    r = await svc.read(ctx.principal, "Health/bp.md")
    assert r["sensitive"] is True
    hits = (await svc.search(ctx.principal, "pressure"))["hits"]
    assert hits[0]["sensitive"] is True


async def test_read_range_and_truncation(notes_root, ctx):
    from selfmcp_server.modules.notes.settings import NotesSettings

    s = NotesService(notes_root, MemoryNoteIndex(), settings=NotesSettings(max_read_chars=20))
    await s.start()
    await s.write(ctx, "AI/l.md", "".join(f"line {i}\n" for i in range(1, 11)), "create")
    r = await s.read(ctx.principal, "AI/l", range_="3-4")
    assert r["content"] == "line 3\nline 4\n" and r["total_lines"] == 10
    r = await s.read(ctx.principal, "AI/l.md")
    assert r["truncated"] and r["content"] == "line 1\nline 2\n" and r["end_line"] == 2
    with pytest.raises(NotesError):
        await s.read(ctx.principal, "AI/l.md", range_="x")


async def test_list_and_move(svc, notes_root, ctx):
    await svc.write(ctx, "AI/sub/a.md", "a", "create")
    await svc.write(ctx, "AI/b.md", "b", "create")
    (notes_root / "AI" / ".hidden.md").write_text("h")
    top = await svc.list(ctx.principal, "AI")
    assert [e["path"] for e in top["entries"]] == ["AI/b.md", "AI/sub/"]
    rec = await svc.list(ctx.principal, "AI", recursive=True)
    assert "AI/sub/a.md" in [e["path"] for e in rec["entries"]]
    n = commit_count(notes_root)
    r = await svc.move(ctx, "AI/b.md", "AI/sub/b2")
    assert r["to"] == "AI/sub/b2.md" and commit_count(notes_root) == n + 1
    assert not (notes_root / "AI/b.md").exists()
    files = sorted(git(notes_root, "show", "--no-renames", "--name-only", "--format=",
                       "HEAD").split())
    assert files == ["AI/b.md", "AI/sub/b2.md"]
    paths = [h["path"] for h in (await svc.search(ctx.principal, "b2"))["hits"]]
    assert paths == ["AI/sub/b2.md"]
    with pytest.raises(NotesError) as e:
        await svc.move(ctx, "AI/sub/a.md", "AI/sub/b2.md")
    assert e.value.code == "already_exists"
    with pytest.raises(NotesError) as e:
        await svc.move(ctx, "AI/sub/a.md", "root.md")
    assert e.value.code == "permission_denied"


async def test_concurrent_writes_serialize(svc, notes_root, ctx):
    await svc.write(ctx, "AI/log.md", "start\n", "create")
    n = commit_count(notes_root)
    await asyncio.gather(*(svc.write(ctx, "AI/log.md", f"entry {i}\n", "append")
                           for i in range(20)),
                         *(svc.write(ctx, f"AI/n{i}.md", f"note {i}", "create")
                           for i in range(10)))
    lines = (notes_root / "AI/log.md").read_text().splitlines()
    assert lines[0] == "start" and sorted(lines[1:]) == sorted(f"entry {i}" for i in range(20))
    assert commit_count(notes_root) == n + 30
    assert git(notes_root, "status", "--porcelain") == ""


async def test_commit_failure_leaves_no_partial_change(svc, notes_root, ctx, monkeypatch):
    from selfmcp_server.modules.notes.git import GitError

    await svc.write(ctx, "AI/k.md", "kept\n", "create")

    async def boom(*a, **k):
        raise GitError(("commit",), 1, "simulated")

    monkeypatch.setattr(svc.git, "commit_paths", boom)
    with pytest.raises(NotesError) as e:
        await svc.write(ctx, "AI/k.md", "lost", "replace")
    assert e.value.code == "git_error"
    with pytest.raises(NotesError):
        await svc.write(ctx, "AI/fresh.md", "x", "create")
    assert (notes_root / "AI/k.md").read_text() == "kept\n"
    assert not (notes_root / "AI/fresh.md").exists()
    assert git(notes_root, "status", "--porcelain") == ""


async def test_index_rebuilt_when_permissions_change(svc, notes_root, ctx):
    (notes_root / "Private").mkdir()
    (notes_root / "Private" / "p.md").write_text("walrus")
    await svc.reindex()
    assert (await svc.search(ctx.principal, "walrus"))["hits"] == []
    perms = notes_root / ".selfmcp" / "permissions.yaml"
    perms.write_text("default: {read: all, write: none}\n")
    os.utime(perms, ns=(5, 5))
    hits = (await svc.search(ctx.principal, "walrus"))["hits"]
    assert [h["path"] for h in hits] == ["Private/p.md"]


async def test_existing_files_imported_on_init(tmp_path, ctx):
    from .conftest import write_perms

    root = tmp_path / "imported"
    (root / "Old").mkdir(parents=True)
    (root / "Old" / "x.md").write_text("# Old note\nkangaroo")
    write_perms(root)
    s = NotesService(root, MemoryNoteIndex())
    await s.start()
    assert "Old/x.md" in git(root, "ls-files")
    assert (await s.search(ctx.principal, "kangaroo"))["hits"][0]["heading"] == "Old note"


async def test_russian_search_stemming(svc, ctx):
    await svc.write(ctx, "AI/ru.md", "# Видео\nГенерация видеороликов и картинок", "create")
    hits = (await svc.search(ctx.principal, "генерации видеоролик"))["hits"]
    assert [h["path"] for h in hits] == ["AI/ru.md"]
    assert (await svc.search(ctx.principal, "видео жираф"))["hits"]  # OR fallback


async def test_index_outage_does_not_break_notes(notes_root, ctx):
    class BrokenIndex:
        async def marker(self):
            raise ConnectionError("db down")

        async def replace_all(self, *a):
            raise ConnectionError("db down")

        async def update(self, *a):
            raise ConnectionError("db down")

        async def search(self, *a, **k):
            raise ConnectionError("db down")

    s = NotesService(notes_root, BrokenIndex())
    await s.start()  # does not raise
    r = await s.write(ctx, "AI/ok.md", "still saved", "create")
    assert r["note_commit"]
    assert (await s.read(ctx.principal, "AI/ok.md"))["content"] == "still saved"
    with pytest.raises(NotesError) as e:
        await s.search(ctx.principal, "saved")
    assert e.value.code == "search_unavailable"


async def test_commit_author_from_credential_not_label(svc, notes_root):
    """IMP-5: a DCR client calling itself "Claude Code" stays unverified; a verified
    connection on a device is named with its family and device."""
    import dataclasses

    from selfmcp_core.testing.device_fakes import device_view

    fake = principal(family="claude-code", label="Claude Code")
    await svc.write(call_context(fake, call_id="c_1"), "AI/a", "x", "create")
    author = git(notes_root, "log", "-1", "--format=%an").strip()
    assert author == "owner via unverified client on unknown device"
    real = principal(family="claude-code", label="owner", client_verified=True)
    dev = device_view("work-laptop")
    vctx = dataclasses.replace(call_context(real, call_id="c_2"), device=dev)
    await svc.write(vctx, "AI/b", "x", "create")
    author = git(notes_root, "log", "-1", "--format=%an").strip()
    assert author == "owner via Claude Code on work-laptop"
