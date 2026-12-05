"""ADR 0097: folder delete and move through notes_delete / notes_move with recursive=true:
one commit, revertable, the same per-folder rules (append-only and read-only refuse)."""

from __future__ import annotations

import pytest

from selfmcp_server.modules.notes import NotesProvider

from .conftest import git, write_perms


@pytest.fixture
def provider(svc):
    return NotesProvider(svc)


async def _write(provider, ctx, path: str, text: str = "x") -> None:
    r = await provider.call("notes_write", {"path": path, "content": text}, ctx)
    assert not r.is_error, r.structured


async def test_tool_schemas_offer_recursive(provider):
    tools = {t.name: t for t in await provider.list_tools()}
    for name in ("notes_delete", "notes_move"):
        assert tools[name].input_schema["properties"]["recursive"]["type"] == "boolean"


async def test_folder_delete_needs_recursive_and_is_one_revertable_commit(provider, ctx,
                                                                         notes_root):
    await _write(provider, ctx, "AI/proj/a.md", "alpha heron")
    await _write(provider, ctx, "AI/proj/sub/b.md", "beta")
    before = git(notes_root, "rev-list", "--count", "HEAD").strip()
    r = await provider.call("notes_delete", {"path": "AI/proj"}, ctx)
    assert r.is_error and r.structured["error"] == "is_folder"
    assert (notes_root / "AI/proj/a.md").exists()
    r = await provider.call("notes_delete", {"path": "AI/proj/", "recursive": True}, ctx)
    assert not r.is_error, r.structured
    assert r.structured["folder"] is True and r.structured["files"] == 2
    assert int(git(notes_root, "rev-list", "--count", "HEAD")) == int(before) + 1
    assert not (notes_root / "AI/proj").exists()
    assert "notes_delete: AI/proj/ (2 files" in git(notes_root, "log", "-1", "--format=%s")
    sha = r.structured["note_commit"]
    r = await provider.call("notes_search", {"query": "heron"}, ctx)
    assert r.structured["hits"] == []
    r = await provider.call("notes_revert", {"sha": sha}, ctx)
    assert not r.is_error, r.structured
    assert (notes_root / "AI/proj/sub/b.md").read_text() == "beta"


async def test_folder_delete_refuses_append_only_read_only_and_hidden(provider, ctx,
                                                                      notes_root):
    await _write(provider, ctx, "Inbox/a.md")
    r = await provider.call("notes_delete", {"path": "Inbox", "recursive": True}, ctx)
    assert r.is_error and r.structured["error"] == "append_only"
    assert (notes_root / "Inbox/a.md").exists()
    # a writable folder holding an append-only subfolder is refused as a whole
    write_perms(notes_root, "default: {read: all, write: none}\nrules:\n"
                "  - {path: \"AI/\", write: all}\n  - {path: \"AI/drop/\", write: append}\n")
    await _write(provider, ctx, "AI/drop/x.md")
    await _write(provider, ctx, "AI/keep.md")
    r = await provider.call("notes_delete", {"path": "AI", "recursive": True}, ctx)
    assert r.is_error and r.structured["error"] == "append_only"
    assert (notes_root / "AI/keep.md").exists()
    # a read-only folder
    (notes_root / "Ref").mkdir()
    (notes_root / "Ref/r.md").write_text("r")
    r = await provider.call("notes_delete", {"path": "Ref", "recursive": True}, ctx)
    assert r.is_error and r.structured["error"] == "permission_denied"
    # a hidden folder looks missing, recursive or not
    write_perms(notes_root)
    (notes_root / "Private").mkdir()
    (notes_root / "Private/p.md").write_text("p")
    for args in ({"path": "Private"}, {"path": "Private", "recursive": True}):
        r = await provider.call("notes_delete", args, ctx)
        assert r.is_error and r.structured["error"] == "not_found", r.structured
    assert (notes_root / "Private/p.md").exists()


async def test_folder_with_a_hidden_file_is_refused(provider, ctx, notes_root):
    await _write(provider, ctx, "AI/odd/a.md")
    (notes_root / "AI/odd/.secret").write_text("s")
    r = await provider.call("notes_delete", {"path": "AI/odd", "recursive": True}, ctx)
    assert r.is_error and r.structured["error"] == "unsupported_content"
    assert (notes_root / "AI/odd/a.md").exists()


async def test_empty_folder_delete_needs_no_commit(provider, ctx, notes_root):
    (notes_root / "AI/empty").mkdir(parents=True)
    head = git(notes_root, "rev-parse", "HEAD")
    r = await provider.call("notes_delete", {"path": "AI/empty", "recursive": True}, ctx)
    assert not r.is_error and r.structured["note_commit"] is None
    assert not (notes_root / "AI/empty").exists()
    assert git(notes_root, "rev-parse", "HEAD") == head


async def test_folder_move_is_one_commit_and_checks_both_sides(provider, ctx, notes_root):
    await _write(provider, ctx, "AI/old/a.md", "a")
    await _write(provider, ctx, "AI/old/deep/b.md", "b")
    r = await provider.call("notes_move", {"from": "AI/old", "to": "AI/new"}, ctx)
    assert r.is_error and r.structured["error"] == "is_folder"
    r = await provider.call("notes_move", {"from": "AI/old", "to": "AI/old/inside",
                                           "recursive": True}, ctx)
    assert r.is_error and r.structured["error"] == "invalid_argument"
    r = await provider.call("notes_move", {"from": "AI/old", "to": "Ref/old",
                                           "recursive": True}, ctx)  # read-only target
    assert r.is_error and r.structured["error"] == "permission_denied"
    r = await provider.call("notes_move", {"from": "AI/old", "to": "AI/new",
                                           "recursive": True}, ctx)
    assert not r.is_error, r.structured
    assert r.structured["moved"] == [["AI/old/a.md", "AI/new/a.md"],
                                     ["AI/old/deep/b.md", "AI/new/deep/b.md"]]
    assert (notes_root / "AI/new/deep/b.md").read_text() == "b"
    assert not (notes_root / "AI/old").exists()
    assert git(notes_root, "status", "--porcelain").strip() == ""
    assert "notes_move: AI/old/ -> AI/new/" in git(notes_root, "log", "-1", "--format=%s")
    await _write(provider, ctx, "Inbox/i.md")
    r = await provider.call("notes_move", {"from": "Inbox", "to": "AI/inbox",
                                           "recursive": True}, ctx)
    assert r.is_error and r.structured["error"] == "append_only"
