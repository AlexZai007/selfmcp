"""PLAN M4 acceptance (WS-Files): the Obsidian Git plugin flow simulated with plain
``git clone`` / ``push`` against ``/git/notes.git``, and every pre-receive rule."""

from __future__ import annotations

import base64

import httpx
import pytest

from selfmcp_core.contracts.notes_git import NOTE_MAX_BYTES

from .conftest import GIT_TOKEN, GUEST_TOKEN, MCP_TOKEN, GitStack, needs_git, posix_only

pytestmark = [pytest.mark.m4, pytest.mark.files, needs_git, posix_only,
              pytest.mark.timeout(120)]


async def test_obsidian_flow_clone_edit_push_pull(git_stack: GitStack) -> None:
    s = git_stack
    svc = s.service
    # the server already has a note (written by an AI client earlier)
    (s.notes_root / "AI").mkdir(exist_ok=True)
    (s.notes_root / "AI" / "plan.md").write_text("# Plan\n\nship it\n", encoding="utf-8")
    await svc.git.commit_paths(["AI/plan.md"], author="t <t@example.test>", message="seed")

    code, out, vault = await s.clone()
    assert code == 0, out
    assert (vault.dir / "AI" / "plan.md").read_text(encoding="utf-8").startswith("# Plan")
    assert not (vault.dir / ".selfmcp").exists()  # permissions never leave the server

    vault.write("Journal/today.md", "# Today\n\nlinked to [[plan]]\n")
    vault.write(".obsidian/app.json", '{"theme": "dark"}\n')  # Obsidian's own folder
    vault.write(".obsidian/snippets/hidden.md", "quokkaword in client settings\n")
    await vault.commit_all()
    code, out = await vault.push()
    assert code == 0, out

    # the server's working tree follows the push, and search sees the new note
    assert (s.notes_root / "Journal" / "today.md").read_text(encoding="utf-8").startswith(
        "# Today")
    from selfmcp_core.testing.fakes import principal

    hits = await svc.search(principal(), "today")
    assert any(h["path"] == "Journal/today.md" for h in hits["hits"])
    # Obsidian's own folder is stored but never indexed or served to tools
    assert (s.notes_root / ".obsidian" / "snippets" / "hidden.md").exists()
    assert not (await svc.search(principal(), "quokkaword"))["hits"]

    # an AI write on the server reaches the clone with a plain pull
    from selfmcp_core.contracts import CallContext

    ctx = CallContext(principal=principal(), call_id="c1", protocol_version="2026-07-28",
                      via="direct", tier="pinned")
    await svc.write(ctx, "AI/idea.md", "new idea\n")
    code, out = await vault.git("pull", "-q", "--ff-only")
    assert (vault.dir / "AI" / "idea.md").read_text(encoding="utf-8") == "new idea\n"


async def test_bearer_header_works_and_credentials_are_checked(git_stack: GitStack) -> None:
    s = git_stack
    async with httpx.AsyncClient(base_url=s.base) as c:
        url = "/git/notes.git/info/refs?service=git-upload-pack"
        r = await c.get(url)
        assert r.status_code == 401 and "Basic" in r.headers["www-authenticate"]
        r = await c.get(url, headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401
        r = await c.get(url, headers={"Authorization": f"Bearer {MCP_TOKEN}"})
        assert r.status_code == 403  # an MCP token is not a git token
        r = await c.get(url, headers={"Authorization": f"Bearer {GUEST_TOKEN}"})
        assert r.status_code == 403  # guests never reach the owner's notes
        basic = base64.b64encode(f"x:{GIT_TOKEN}".encode()).decode()
        r = await c.get(url, headers={"Authorization": f"Basic {basic}"})
        assert r.status_code == 200
        assert r.headers["content-type"] == "application/x-git-upload-pack-advertisement"
        # only main is advertised
        assert b"refs/heads/main" in r.content
        # dumb HTTP and arbitrary files are not served
        r = await c.get("/git/notes.git/HEAD", headers={"Authorization": f"Basic {basic}"})
        assert r.status_code == 404
        r = await c.get("/git/notes.git/config", headers={"Authorization": f"Basic {basic}"})
        assert r.status_code == 404


async def test_clone_refused_without_git_token(git_stack: GitStack) -> None:
    code, _, _ = await git_stack.clone("nope", token=MCP_TOKEN)
    assert code != 0
    code, _out, _ = await git_stack.clone("nope2", token=None)
    assert code != 0


async def _fresh(s: GitStack, name: str):  # type: ignore[no-untyped-def]
    code, out, vault = await s.clone(name)
    assert code == 0, out
    return vault


@pytest.mark.parametrize(("path", "content", "code"), [
    (".selfmcp/permissions.yaml", "default: {read: all, write: all}\n", "protected_path"),
    (".gitignore", "*\n", "protected_path"),
    (".gitattributes", "* filter=x\n", "protected_path"),
    ("Notes/.hidden.md", "x\n", "bad_path"),
    ("Notes/con.md", "x\n", "bad_path"),
    (".obsidian/.gitignore", "*\n", "protected_path"),
])
async def test_bad_paths_are_rejected(git_stack: GitStack, path: str, content: str,
                                      code: str) -> None:
    s = git_stack
    vault = await _fresh(s, "v-" + code + str(abs(hash(path)) % 1000))
    head = await s.service.git.head()
    vault.write(path, content)
    await vault.git("add", "-A", "-f")
    await vault.git("commit", "-q", "-m", "bad")
    rc, out = await vault.push()
    assert rc != 0
    assert f"rejected: {code}" in out, out
    assert await s.service.git.head() == head  # nothing moved
    assert not (s.notes_root / path).exists() or path.startswith(".selfmcp")


async def test_intermediate_commit_is_checked_too(git_stack: GitStack) -> None:
    """A refused file added and removed again inside one push is still refused: a later
    clone would fetch it from history."""
    s = git_stack
    vault = await _fresh(s, "v-intermediate")
    vault.write("Notes/.secret.md", "x\n")
    await vault.git("add", "-A", "-f")
    await vault.git("commit", "-q", "-m", "add")
    await vault.git("rm", "-q", "Notes/.secret.md")
    await vault.git("commit", "-q", "-m", "remove")
    rc, out = await vault.push()
    assert rc != 0 and "rejected: bad_path Notes/.secret.md" in out, out


async def test_symlink_and_submodule_rejected(git_stack: GitStack) -> None:
    s = git_stack
    vault = await _fresh(s, "v-link")
    (vault.dir / "Notes").mkdir()
    (vault.dir / "Notes" / "link.md").symlink_to("/etc/hosts")
    await vault.commit_all("link")
    rc, out = await vault.push()
    assert rc != 0 and "rejected: symlink Notes/link.md" in out, out

    vault = await _fresh(s, "v-gitlink")
    head = (await vault.git("rev-parse", "HEAD"))[1].strip()
    await vault.git("update-index", "--add", "--cacheinfo", f"160000,{head},Sub")
    await vault.git("commit", "-q", "-m", "gitlink")
    rc, out = await vault.push()
    assert rc != 0 and "rejected: symlink Sub" in out, out


async def test_large_blob_rejected(git_stack: GitStack) -> None:
    s = git_stack
    vault = await _fresh(s, "v-big")
    vault.write("Notes/big.txt", b"a" * (NOTE_MAX_BYTES + 1))
    await vault.commit_all("big")
    rc, out = await vault.push()
    assert rc != 0 and "rejected: too_large Notes/big.txt" in out, out


async def test_refs_force_delete_rejected(git_stack: GitStack) -> None:
    s = git_stack
    vault = await _fresh(s, "v-refs")
    vault.write("Notes/a.md", "a\n")
    await vault.commit_all("a")
    rc, out = await vault.push("origin", "HEAD:refs/heads/other")
    assert rc != 0, out
    rc, out = await vault.push("origin", "refs/heads/main:refs/tags/v1")
    assert rc != 0, out
    rc, out = await vault.push("origin", ":main")
    assert rc != 0, out
    # rewrite history: non-fast-forward, even with --force
    rc, out = await vault.push()
    assert rc == 0, out
    await vault.git("reset", "-q", "--hard", "HEAD~1")
    vault.write("Notes/b.md", "b\n")
    await vault.commit_all("b")
    rc, out = await vault.push("--force")
    assert rc != 0, out
    assert (s.notes_root / "Notes" / "a.md").exists()  # the server kept its history


async def test_push_behind_server_must_pull_first(git_stack: GitStack) -> None:
    s = git_stack
    vault = await _fresh(s, "v-behind")
    (s.notes_root / "AI").mkdir(exist_ok=True)
    (s.notes_root / "AI" / "x.md").write_text("server side\n", encoding="utf-8")
    await s.service.git.commit_paths(["AI/x.md"], author="t <t@example.test>", message="ai")
    vault.write("Notes/mine.md", "mine\n")
    await vault.commit_all("mine")
    rc, out = await vault.push()
    assert rc != 0  # git itself: fetch first
    await vault.git("pull", "-q", "--no-rebase", "--no-edit")
    rc, out = await vault.push()
    assert rc == 0, out  # a client-side merge commit is fine
    assert (s.notes_root / "Notes" / "mine.md").exists()


async def test_pushed_commits_are_labelled_by_the_server(git_stack: GitStack) -> None:
    """A client can write any author (here it claims to be the panel); history labels every
    pushed commit from the server's push log, not from the author field (ADR 0004 #4)."""
    from selfmcp_server.modules.notes_web import push_log_path
    from selfmcp_server.modules.notes_web.owner_ops import OwnerNotes
    from selfmcp_server.modules.notes_web.push_log import GIT_REMOTE_LABEL, PushLog

    s = git_stack
    forged = "owner via panel <noreply@selfmcp.invalid>"
    code, out, vault = await s.clone()
    assert code == 0, out
    vault.write("Notes/one.md", "one\n")
    await vault.git("add", "-A")
    await vault.git("commit", "-q", "-m", "first", f"--author={forged}")
    vault.write("Notes/two.md", "two\n")
    await vault.git("add", "-A")
    await vault.git("commit", "-q", "-m", "second", f"--author={forged}")
    code, out = await vault.push()
    assert code == 0, out

    owner = OwnerNotes(s.service, push_log=PushLog(push_log_path(s.app.state.ctx)))
    history = await owner.history("")
    pushed = [c for c in history if c.message in ("first", "second")]
    assert len(pushed) == 2
    assert all(c.author.startswith(GIT_REMOTE_LABEL) for c in pushed)
    commit, _ = await owner.commit(pushed[0].sha)
    assert commit.author == f"{GIT_REMOTE_LABEL} (commit says: owner via panel)"
