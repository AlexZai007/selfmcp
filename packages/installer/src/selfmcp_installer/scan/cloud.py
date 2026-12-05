"""Download cloud placeholders before the scan, never hanging (ADR 0103).

macOS (iCloud Drive, "Optimize Mac Storage"): ``brctl download <file>`` asks the iCloud
daemon to fetch a file; an evicted file shows as ``.<name>.icloud`` or as a dataless
file. Windows (OneDrive Files On-Demand): ``attrib +P <file>`` pins it, which downloads
it. Each command has its own timeout and the whole step a deadline; whatever is still a
placeholder afterwards is reported and skipped, like the "skip" choice.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from selfmcp_installer.clients.system import CommandRunner
from selfmcp_installer.contracts.types import OsName
from selfmcp_installer.paths.host import icloud_stub_target

DEADLINE_S = 300.0  # the whole download step
COMMAND_TIMEOUT_S = 20.0
POLL_S = 3.0


@dataclass
class HydrateReport:
    asked: int = 0
    downloaded: int = 0
    left: list[Path] = field(default_factory=list)
    problem: str | None = None  # plain text: why nothing could be asked


def real_name(p: Path) -> Path:
    """``.Note.md.icloud`` -> ``Note.md`` (the path the download command takes)."""
    target = icloud_stub_target(p.name)
    return p.with_name(target) if target else p


def _argv(os_name: OsName, runner: CommandRunner, path: Path) -> list[str] | None:
    if os_name == "macos":
        exe = runner.which("brctl")
        return [exe, "download", str(path)] if exe else None
    exe = runner.which("attrib")
    return [exe, "+P", str(path)] if exe else None


async def hydrate(paths: Sequence[Path], os_name: OsName, runner: CommandRunner, *,
                  still_placeholder: Callable[[Path], bool],
                  sleep: Callable[[float], Awaitable[None]],
                  progress: Callable[[str], None] = lambda _m: None,
                  deadline_s: float = DEADLINE_S,
                  clock: Callable[[], float] = time.monotonic) -> HydrateReport:
    rep = HydrateReport()
    end = clock() + deadline_s
    targets = list(dict.fromkeys(real_name(p) for p in paths))
    for i, p in enumerate(targets):
        if clock() >= end:
            break
        argv = _argv(os_name, runner, p)
        if argv is None:
            rep.problem = ("the download command (brctl on macOS, attrib on Windows) was "
                           "not found; these files are skipped")
            break
        runner.run(argv, timeout=COMMAND_TIMEOUT_S)
        rep.asked += 1
        if i % 25 == 24:
            progress(f"Asked to download {i + 1} of {len(targets)} cloud files")
    waiting = list(targets[:rep.asked])
    while waiting and clock() < end:
        waiting = [p for p in waiting if _still(p, still_placeholder)]
        if not waiting:
            break
        progress(f"Waiting for {len(waiting)} cloud file(s) to download")
        await sleep(POLL_S)
    rep.left = [p for p in targets if _still(p, still_placeholder)]
    rep.downloaded = len(targets) - len(rep.left)
    return rep


def _still(p: Path, still_placeholder: Callable[[Path], bool]) -> bool:
    stub = p.with_name(f".{p.name}.icloud")
    return stub.exists() or (p.exists() and still_placeholder(p))
