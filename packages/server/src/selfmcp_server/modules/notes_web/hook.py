"""``pre-receive`` hook entry: ``python -m selfmcp_server.modules.notes_web.hook``.

Installed only for ``git http-backend`` runs of ``/git/notes.git`` (the notes module's own
git calls keep ``core.hooksPath`` disabled). Reads ``<old> <new> <ref>`` lines on stdin,
prints the verdict (git shows it as ``remote: ...``) and exits 1 to refuse the push.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from selfmcp_core.contracts.notes_git import RefUpdate


def parse(lines: str) -> list[RefUpdate]:
    out = []
    for line in lines.splitlines():
        parts = line.split()
        if len(parts) == 3:
            out.append(RefUpdate(old=parts[0], new=parts[1], ref=parts[2]))
    return out


def main() -> int:
    from selfmcp_server.modules.notes_web.prereceive import GitPreReceive

    updates = parse(sys.stdin.read(1_000_000))
    q = os.environ.get("GIT_QUARANTINE_PATH")
    checker = GitPreReceive(git_bin=os.environ.get("SELFMCP_HOOK_GIT", "git"),
                            quarantine=Path(q) if q else None)
    try:
        verdict = asyncio.run(checker.check(updates))
    except Exception as exc:  # fail closed
        print(f"rejected: internal check error ({type(exc).__name__})")
        return 1
    if verdict.ok:
        return 0
    print(verdict.message())
    print("Nothing was changed on the server. Fix the paths above in your clone and push "
          "again.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
