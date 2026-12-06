"""What the owner chose to move, asked once after the scan (ADR 0103).

- ``include_memory``: Claude Code's per-project memory files
  (``~/.claude/projects/*/memory``). **Off by default**: many owners keep the built-in
  memory off on purpose and its old files are stale; when off they are reported as
  ``excluded`` (reason ``claude_memory_off``) and never read, uploaded or trashed.
- ``cloud``: files that are only cloud placeholders (iCloud "Optimize Mac Storage",
  OneDrive Files On-Demand). ``download`` asks the OS to fetch them before the scan
  (bounded in time, see ``scan.cloud``); ``skip`` reports them and moves on.

Saved in ``~/.selfmcp/scan-choices.json`` (no content) so the filter, the upload and a
resumed install scan exactly the same files.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

CHOICES_FILE = "scan-choices.json"
MEMORY_OFF = "claude_memory_off"
OWNER_SKIP = "owner_skipped"
CloudChoice = Literal["skip", "download"]


@dataclass(frozen=True)
class ScanOptions:
    include_memory: bool = False
    cloud: CloudChoice = "skip"
    skip: tuple[str, ...] = ()

    def skipped(self, rel: str) -> bool:
        """``rel`` is at or under a path the owner chose to leave here (case-insensitive,
        like the file systems the scan reads)."""
        k = rel.lower()
        return any(k == s.lower() or k.startswith(s.lower().rstrip("/") + "/")
                   for s in self.skip)


def load_options(selfmcp_dir: Path) -> ScanOptions | None:
    """The saved choices, or ``None`` when the owner was not asked yet."""
    try:
        data = json.loads((selfmcp_dir / CHOICES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    cloud = data.get("cloud") if data.get("cloud") in ("skip", "download") else "skip"
    raw = data.get("skip")
    skip = tuple(sorted({str(x) for x in raw if isinstance(x, str) and x.strip("/")})) \
        if isinstance(raw, list) else ()
    return ScanOptions(include_memory=data.get("include_memory") is True,
                       cloud=cloud, skip=skip)  # type: ignore[arg-type]


def save_options(selfmcp_dir: Path, opts: ScanOptions) -> None:
    from selfmcp_installer.scan.phase import write_own_file

    data = asdict(opts)
    data["skip"] = sorted(set(opts.skip))
    write_own_file(selfmcp_dir / CHOICES_FILE, json.dumps(data, indent=1) + "\n")
