"""Server-side record of commits that arrived over ``/git/notes.git`` (ADR 0004 #4,
ADR 0053 #10).

A pushed commit keeps whatever author the git client wrote, so the viewer never shows that
name as the author. ``GitRemote`` calls ``record`` under the notes lock after a push moved
HEAD; the viewer labels every recorded sha "pushed over the git remote".
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

from selfmcp_server.modules.notes.git import GitRepo

_SHA = re.compile(r"[0-9a-f]{40}")
GIT_REMOTE_LABEL = "owner via git remote"


class PushLog:
    def __init__(self, path: Path) -> None:
        self.path = path  # <data>/notes-git/pushed-commits (server data, append-only)
        self._cache: tuple[tuple[int, int], frozenset[str]] | None = None

    async def record(self, git: GitRepo, before: str | None, after: str | None) -> int:
        if after is None:
            return 0
        rng = [f"{before}..{after}"] if before else [after]
        out = await git.run("rev-list", *rng)
        shas = [s for s in out.split() if _SHA.fullmatch(s)]
        if shas:
            await asyncio.to_thread(self._append, shas)
        return len(shas)

    def _append(self, shas: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="ascii") as fh:
            fh.write("".join(f"{s}\n" for s in shas))
            fh.flush()
            os.fsync(fh.fileno())

    def pushed(self) -> frozenset[str]:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return frozenset()
        key = (st.st_mtime_ns, st.st_size)
        if self._cache is None or self._cache[0] != key:
            text = self.path.read_text(encoding="ascii", errors="replace")
            self._cache = (key, frozenset(s for s in text.split() if _SHA.fullmatch(s)))
        return self._cache[1]

    def label(self, sha: str, author: str) -> str:
        """Author line for the viewer: never the client-written name for pushed commits."""
        if sha in self.pushed():
            return f"{GIT_REMOTE_LABEL} (commit says: {author[:80]})"
        return author
