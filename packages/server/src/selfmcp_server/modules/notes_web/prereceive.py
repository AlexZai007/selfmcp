"""Pre-receive check for ``/git/notes.git`` (ARCH §8.1; ADR 0050 #10, ADR 0053).

Runs inside ``git receive-pack`` as the ``pre-receive`` hook (``hook.py``), after the pack
is stored in git's quarantine and before any ref moves. Every commit the push brings is
checked against its parents, not only the final tree, so nothing refused can hide in an
intermediate commit that a later clone would fetch:

* refs: only ``refs/heads/main``, no delete, fast-forward only;
* paths: the notes path validator (ARCH §8.2) plus the protected list
  (``.selfmcp/**``, ``.git*`` metadata incl. ``.gitignore``); the one dot folder accepted is
  ``.obsidian/`` (Obsidian's own settings; never listed, indexed or served to tools);
* entries: no symlinks (120000), no gitlinks/submodules (160000);
* sizes: one blob <= 5 MiB, the whole push <= 50 MiB, at most ``MAX_COMMITS`` commits.

Messages name the rule and the path, never file content.
"""

from __future__ import annotations

import asyncio
import os
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path

from selfmcp_core.contracts.notes_git import (
    ALLOWED_REF,
    NOTE_MAX_BYTES,
    PUSH_MAX_BYTES,
    ZERO_SHA,
    PushReject,
    PushVerdict,
    RefUpdate,
    check_ref,
    protected,
)
from selfmcp_server.modules.notes.paths import PathError, PathValidator

MAX_COMMITS = 5_000
CLIENT_DIRS = (".obsidian/",)  # client settings folders a clone may carry
EXTRA_PROTECTED = (".gitignore",)  # would make the server's own ``git add`` fail
_SYMLINK, _GITLINK = "120000", "160000"
_VALIDATOR = PathValidator()


def check_path(path: str) -> PushReject | None:
    """One path a pushed commit adds or changes."""
    if protected(path) or any(c == path or path.endswith("/" + c) or path.startswith(c + "/")
                              for c in EXTRA_PROTECTED) or "/.git/" in f"/{path}":
        return PushReject("protected_path", path[:200])
    rest = path
    for prefix in CLIENT_DIRS:
        if path.startswith(prefix):
            rest = path[len(prefix):]
            break
    try:
        normal = _VALIDATOR.normalize(rest)
    except PathError:
        return PushReject("bad_path", path[:200])
    if normal != unicodedata.normalize("NFC", rest):
        return PushReject("bad_path", path[:200])
    return None


class GitPreReceive:
    """``contracts.notes_git.PreReceive`` over the git CLI.

    ``env`` is the hook's environment (``GIT_DIR``, the quarantine object directories);
    ``quarantine`` is ``$GIT_QUARANTINE_PATH`` when git sets it (the push's own objects)."""

    def __init__(self, *, git_bin: str = "git", env: Mapping[str, str] | None = None,
                 cwd: Path | None = None, quarantine: Path | None = None,
                 max_blob: int = NOTE_MAX_BYTES, max_push: int = PUSH_MAX_BYTES) -> None:
        self.git_bin = git_bin
        self.env = dict(env if env is not None else os.environ)
        self.cwd = cwd
        self.quarantine = quarantine
        self.max_blob = max_blob
        self.max_push = max_push

    async def _git(self, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]:
        proc = await asyncio.create_subprocess_exec(
            self.git_bin, *args, cwd=self.cwd, env=self.env,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await proc.communicate(stdin)
        return proc.returncode or 0, out

    async def _current(self, ref: str) -> str:
        code, out = await self._git("rev-parse", "--verify", "-q", ref)
        return out.decode().strip() if code == 0 else ZERO_SHA

    def _push_size(self) -> int:
        if self.quarantine is None or not self.quarantine.is_dir():
            return 0
        total = 0
        for dirpath, _, files in os.walk(self.quarantine):
            for f in files:
                try:
                    total += os.lstat(os.path.join(dirpath, f)).st_size
                except OSError:
                    continue
        return total

    async def _new_commits(self, update: RefUpdate) -> list[str] | None:
        args = ["rev-list", "--topo-order", f"--max-count={MAX_COMMITS + 1}", update.new]
        if not update.is_create:
            args.append(f"^{update.old}")
        code, out = await self._git(*args)
        if code != 0:
            return None
        return out.decode().split()

    async def _entries(self, commit: str) -> list[tuple[str, str, str, str]]:
        """(new mode, new sha, status, path) for every path the commit adds or changes,
        against each parent (``-m``), or against the empty tree for a root commit."""
        code, out = await self._git("diff-tree", "-r", "-z", "--raw", "--no-renames",
                                    "--root", "-m", "--no-commit-id", commit)
        if code != 0:
            raise RuntimeError("diff-tree failed")
        items = out.split(b"\x00")
        result: list[tuple[str, str, str, str]] = []
        i = 0
        while i + 1 < len(items):
            meta, path = items[i], items[i + 1]
            i += 2
            if not meta.startswith(b":"):
                continue
            parts = meta[1:].decode().split()
            if len(parts) < 5:
                continue
            _, new_mode, _, new_sha, status = parts[:5]
            if status.startswith("D"):
                continue
            result.append((new_mode, new_sha, status, path.decode("utf-8", "replace")))
        return result

    async def _sizes(self, shas: Sequence[str]) -> dict[str, int]:
        if not shas:
            return {}
        _, out = await self._git(
            "cat-file", "--batch-check=%(objectname) %(objectsize)",
            stdin=("\n".join(shas) + "\n").encode())
        sizes: dict[str, int] = {}
        for line in out.decode().splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                sizes[parts[0]] = int(parts[1])
        return sizes

    async def check(self, updates: Sequence[RefUpdate]) -> PushVerdict:
        rejects: list[PushReject] = []
        if self._push_size() > self.max_push:
            return PushVerdict((PushReject("too_large", "push"),))
        for update in updates:
            bad = check_ref(update)
            if bad is not None:
                rejects.append(bad)
                continue
            current = await self._current(ALLOWED_REF)
            if update.old != current:
                rejects.append(PushReject("non_fast_forward", update.ref))
                continue
            if not update.is_create:
                code, _ = await self._git("merge-base", "--is-ancestor", update.old, update.new)
                if code != 0:
                    rejects.append(PushReject("non_fast_forward", update.ref))
                    continue
            commits = await self._new_commits(update)
            if commits is None:
                rejects.append(PushReject("non_fast_forward", update.ref))
                continue
            if len(commits) > MAX_COMMITS:
                rejects.append(PushReject("too_large", f"more than {MAX_COMMITS} commits"))
                continue
            rejects += await self._check_commits(commits)
        # one line per path is enough for the owner to fix the clone
        seen: set[tuple[str, str]] = set()
        unique = []
        for r in rejects:
            if (r.code, r.detail) not in seen:
                seen.add((r.code, r.detail))
                unique.append(r)
        return PushVerdict(tuple(unique[:50]))

    async def _check_commits(self, commits: Sequence[str]) -> list[PushReject]:
        rejects: list[PushReject] = []
        blobs: dict[str, str] = {}
        for commit in commits:
            for mode, sha, _status, path in await self._entries(commit):
                if mode == _SYMLINK:
                    rejects.append(PushReject("symlink", path[:200]))
                    continue
                if mode == _GITLINK:
                    rejects.append(PushReject("symlink", path[:200]))  # submodule entry
                    continue
                bad = check_path(path)
                if bad is not None:
                    rejects.append(bad)
                    continue
                blobs.setdefault(sha, path)
        sizes = await self._sizes(list(blobs))
        for sha, path in blobs.items():
            if sizes.get(sha, 0) > self.max_blob:
                rejects.append(PushReject("too_large", path[:200]))
        return rejects
