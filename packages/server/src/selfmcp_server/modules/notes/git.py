"""Thin async wrapper over the ``git`` CLI for the notes repository (ARCH §8.1).

Every invocation ignores user/system git config, disables hooks and signing, and pins
the committer identity, so the server behaves the same on any host.
"""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

COMMITTER_NAME = "SelfMCP"
COMMITTER_EMAIL = "noreply@selfmcp.invalid"
EXCLUDES = (".selfmcp/", ".DS_Store", "Thumbs.db")


class GitError(RuntimeError):
    def __init__(self, args: tuple[str, ...], code: int, stderr: str) -> None:
        super().__init__(f"git {' '.join(args[:2])} failed ({code}): {stderr.strip()[:300]}")
        self.code = code
        self.stderr = stderr


@dataclass(frozen=True)
class Commit:
    sha: str
    at: datetime
    author: str
    message: str


class GitRepo:
    def __init__(self, root: Path, *, git_bin: str = "git") -> None:
        self.root = root
        self.git_bin = git_bin

    @property
    def _hooks_path(self) -> str:
        if sys.platform == "win32":  # /dev/null is not a path there; use an empty folder
            return str(self.root / ".git" / "selfmcp-no-hooks")
        return os.devnull

    def _env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update({
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_COMMITTER_NAME": COMMITTER_NAME,
            "GIT_COMMITTER_EMAIL": COMMITTER_EMAIL,
            "LC_ALL": "C",
        })
        return env

    async def run(self, *args: str, check: bool = True, stdin: bytes | None = None) -> str:
        cmd = (
            self.git_bin,
            "-c", f"core.hooksPath={self._hooks_path}",
            "-c", f"safe.directory={self.root}",
            "-c", "commit.gpgSign=false",
            "-c", "core.autocrlf=false",
            "-c", "core.quotePath=false",
            "-c", "core.symlinks=false",
            "-c", "advice.detachedHead=false",
            *args,
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=self.root, env=self._env(),
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate(stdin)
        code = proc.returncode or 0
        if check and code != 0:
            raise GitError(args, code, err.decode("utf-8", "replace"))
        return out.decode("utf-8", "replace")

    # ---- repository setup
    async def ensure(self) -> None:
        """Create the repo if missing (initial commit includes files already present)."""
        self.root.mkdir(parents=True, exist_ok=True)
        if not (self.root / ".git").exists():
            await self.run("init", "-q", "-b", "main")
        await asyncio.to_thread(self._write_local_config)
        if await self.head() is None:
            await self.run("add", "-A")
            await self.run("commit", "-q", "--allow-empty", "-m", "notes: initialize repository",
                           f"--author={COMMITTER_NAME} <{COMMITTER_EMAIL}>")

    def _write_local_config(self) -> None:
        if sys.platform == "win32":
            Path(self._hooks_path).mkdir(parents=True, exist_ok=True)
        exclude = self.root / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        missing = [e for e in EXCLUDES if e not in current.splitlines()]
        if missing:
            with exclude.open("a", encoding="utf-8") as fh:
                fh.write(("" if current.endswith("\n") or not current else "\n")
                         + "\n".join(missing) + "\n")

    async def head(self) -> str | None:
        out = await self.run("rev-parse", "--verify", "-q", "HEAD", check=False)
        sha = out.strip()
        return sha or None

    # ---- commits
    async def _stageable(self, paths: list[str]) -> list[str]:
        """Paths git can stage: present on disk or tracked (a moved-away untracked note
        is neither, and ``git add -A -- <it>`` would fail with 'pathspec did not match')."""
        out = await self.run("ls-files", "-z", "--", *paths)
        tracked = {p for p in out.split("\x00") if p}
        on_disk = await asyncio.to_thread(
            lambda: {p for p in paths if os.path.lexists(self.root / p)})
        return [p for p in paths if p in tracked or p in on_disk]

    async def commit_paths(self, paths: list[str], *, author: str, message: str) -> str | None:
        """Stage exactly ``paths`` (adds, edits, deletions) and commit; None if no change."""
        paths = await self._stageable(paths)
        if not paths:
            return None
        await self.run("add", "-A", "--", *paths)
        staged = await self.run("diff", "--cached", "--name-only", "-z", "--", *paths)
        if not staged.strip("\x00"):
            return None
        await self.run("commit", "-q", "--no-verify", "-m", message, f"--author={author}",
                       "--", *paths)
        head = await self.head()
        assert head is not None
        return head

    async def unstage(self, paths: list[str]) -> None:
        """Drop ``paths`` from the index after a failed commit. Never touches the working
        tree: the caller restores its own snapshot (untracked notes have no other copy)."""
        await self.run("reset", "-q", "--", *paths, check=False)

    async def log(self, path: str | None, limit: int, *, follow: bool = True) -> list[Commit]:
        fmt = "%H%x1f%aI%x1f%an%x1f%s%x1e"
        args = ["log", f"--max-count={limit}", f"--format={fmt}"]
        if path:
            args += [*(["--follow"] if follow else []), "--", path]
        out = await self.run(*args)
        commits = []
        for rec in out.split("\x1e"):
            rec = rec.strip()
            if not rec:
                continue
            sha, at, author, subject = rec.split("\x1f", 3)
            commits.append(Commit(sha, datetime.fromisoformat(at), author, subject))
        return commits

    async def touched_paths(self, shas: list[str]) -> dict[str, list[str]]:
        """Every path each commit touched (both sides of renames), in one git call."""
        if not shas:
            return {}
        out = await self.run("diff-tree", "--stdin", "-r", "--name-only", "-z", "--no-renames",
                             "--root", "--always", "--format=%x1e%H",
                             stdin=("\n".join(shas) + "\n").encode())
        result: dict[str, list[str]] = {}
        for rec in out.split("\x1e"):
            items = [x.strip("\n") for x in rec.split("\x00")]
            items = [x for x in items if x]
            if items:
                result[items[0]] = items[1:]
        return result

    async def resolve_commit(self, rev: str) -> str | None:
        out = await self.run("rev-parse", "--verify", "-q", f"{rev}^{{commit}}", check=False)
        return out.strip() or None

    async def parents(self, sha: str) -> list[str]:
        out = await self.run("rev-list", "--parents", "-n", "1", sha)
        return out.split()[1:]

    async def changed_paths(self, sha: str) -> list[str]:
        """All paths a commit touched (both sides of renames)."""
        out = await self.run("diff-tree", "--no-commit-id", "--name-only", "-r", "-z",
                             "--no-renames", "--root", sha)
        return [p for p in out.split("\x00") if p]

    async def revert(self, sha: str, *, author: str, message: str) -> str | None:
        """Undo one commit on top of HEAD; raises ``GitError`` on conflict (tree restored)."""
        try:
            await self.run("revert", "--no-commit", "--no-edit", sha)
        except GitError:
            await self.run("revert", "--abort", check=False)
            raise
        staged = await self.run("diff", "--cached", "--name-only")
        if not staged.strip():
            await self.run("revert", "--quit", check=False)
            return None
        await self.run("commit", "-q", "--no-verify", "-m", message, f"--author={author}")
        await self.run("revert", "--quit", check=False)
        return await self.head()
