"""Phase 6 "scan" (ARCH §13.3): run the scanners, offer Rescan for refused folders (O7),
store the public findings file in ``~/.selfmcp/`` and the counts in the state."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import OsName, PhaseId
from selfmcp_installer.contracts.ui import Choice, Form, FormField, WizardBridge
from selfmcp_installer.scan.reader import HostReader
from selfmcp_installer.scan.scanner import FINDINGS_FILE, ScanResult, scan

DENIED_FORM = "scan.denied"


def write_own_file(path: Path, text: str) -> None:
    """Write one of the installer's own files atomically, owner-only where POSIX allows.
    Replaces only a previous copy of the same installer file (never user data)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def denied_form(result: ScanResult) -> Form:
    fixes = [str(f.payload["fix"]) for f in result.of("permission_denied")]
    intro = "\n\n".join(fixes)
    if len(intro) > 3900:
        intro = intro[:3900] + "\n…"
    return Form(id=DENIED_FORM, phase="scan", title="Some folders could not be read",
                intro=intro, submit="Continue", fields=(FormField(
                    name="next", kind="choice", label="What next", default="rescan",
                    choices=(Choice(value="rescan", label="Rescan (after the fix above)"),
                             Choice(value="skip", label="Continue without these folders"))),))


@dataclass
class ScanPhase:
    env: Mapping[str, str]
    selfmcp_dir: Path
    reader: Callable[[OsName], HostReader] = field(default=lambda os_name: HostReader(
        os=os_name))
    extra_vaults: tuple[Path, ...] = ()
    max_rescans: int = 5
    id: PhaseId = "scan"
    last: ScanResult | None = field(default=None, repr=False)

    def check(self, state: InstallState) -> bool:
        return state.scan is not None and (self.selfmcp_dir / state.scan.findings_file).is_file()

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        result: ScanResult | None = None
        for attempt in range(self.max_rescans + 1):
            ui.progress("Scanning this computer for notes, skills and MCP settings")
            result = scan(state.os, self.env, reader=self.reader(state.os),
                          extra_vaults=self.extra_vaults)
            if not result.of("permission_denied") or attempt == self.max_rescans:
                break
            answers = await ui.ask(denied_form(result))
            if (answers.picked("next") or ("rescan",))[0] == "skip":
                break
        assert result is not None
        self.last = result
        counts = result.counts()
        ui.progress("Found " + ", ".join(f"{n} {k.replace('_', ' ')}"
                                         for k, n in counts.items()))
        write_own_file(self.selfmcp_dir / FINDINGS_FILE,
                      "\n".join(result.public_lines()) + "\n")
        return state.touch(scan=result.summary(FINDINGS_FILE))
