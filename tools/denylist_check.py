"""External deny-list check (ARCH S25): personal terms that must never enter the repo.

The list lives OUTSIDE the repo (it is itself personal): ``$SELFMCP_DENYLIST`` or
``~/.config/selfmcp/denylist.txt``; one case-insensitive literal per line, ``#`` comments.
Usage: ``denylist_check.py FILE...`` (pre-commit) or ``denylist_check.py --all`` (git ls-files).
No list file -> prints a notice and passes.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _list_path() -> Path:
    env = os.environ.get("SELFMCP_DENYLIST")
    return Path(env) if env else Path.home() / ".config" / "selfmcp" / "denylist.txt"


def _terms(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [t.strip().lower() for t in lines if t.strip() and not t.lstrip().startswith("#")]


def main(argv: list[str]) -> int:
    path = _list_path()
    if not path.is_file():
        print(f"denylist: no list at {path}; skipped")
        return 0
    terms = _terms(path)
    if argv == ["--all"]:
        files = subprocess.run(["git", "ls-files"], check=True, capture_output=True,  # noqa: S607
                               text=True).stdout.split()
    else:
        files = argv
    hits = 0
    for f in files:
        p = Path(f)
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            continue
        for i, term in enumerate(terms):
            if term in text:
                # Never print the term itself: CI logs may be public.
                print(f"denylist: {f} contains entry #{i + 1}")
                hits += 1
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
