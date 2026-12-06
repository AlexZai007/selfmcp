"""Phase 6 "scan" (ARCH §13.3): run the scanners, offer Rescan for refused folders (O7),
store the public findings file in ``~/.selfmcp/`` and the counts in the state."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from selfmcp_installer.clients.system import CommandRunner, SubprocessRunner
from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import OsName, PhaseId
from selfmcp_installer.contracts.ui import Choice, Form, FormField, Item, WizardBridge
from selfmcp_installer.scan import tree
from selfmcp_installer.scan.cloud import hydrate
from selfmcp_installer.scan.options import (
    MEMORY_OFF,
    ScanOptions,
    load_options,
    save_options,
)
from selfmcp_installer.scan.reader import HostReader
from selfmcp_installer.scan.scanner import FINDINGS_FILE, ScanResult, scan
from selfmcp_installer.scan.tree import human_size

DENIED_FORM = "scan.denied"
CHOICES_FORM = "scan.choices"
CHECK_FORM = "scan.check"
TREE_FIELD = "files"
APP_NAMES = {"claude_code": "Claude Code", "claude_desktop": "Claude Desktop",
             "cursor": "Cursor", "codex": "Codex", "opencode": "OpenCode"}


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


def _n(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def found_lines(result: ScanResult) -> str:
    """What the scan found, in plain words (counts only)."""
    vaults = result.of("obsidian_vault")
    notes = sum(int(f.payload.get("notes", 0)) for f in vaults)
    mcps = [f for f in result.of("mcp_entry") if f.payload.get("name") != "self"]
    parts = [_n(len(vaults), "Obsidian vault") + f" ({_n(notes, 'note')})",
             _n(len(result.of("claude_skill")), "skill"),
             _n(len(result.of("claude_md", "codex_agents_md")), "instructions file"),
             _n(len(mcps), "MCP server") + " in your AI apps"]
    return "Found: " + ", ".join(parts) + "."


def memory_files(result: ScanResult) -> int:
    return sum(1 for f in result.of("excluded") if f.payload.get("reason") == MEMORY_OFF) \
        + len(result.of("claude_memory"))


def _mcp_items(result: ScanResult) -> tuple[Item, ...]:
    out: dict[str, set[str]] = {}
    for f in result.of("mcp_entry"):
        name = str(f.payload.get("name", ""))
        if name and name != "self":
            out.setdefault(name, set()).add(APP_NAMES.get(str(f.payload.get("client")),
                                                          str(f.payload.get("client"))))
    return tuple(Item(label=n[:200], detail=", ".join(sorted(apps)))
                 for n, apps in sorted(out.items(), key=lambda kv: kv[0].lower()))


def choices_form(result: ScanResult, nodes: list[tree.Node] | None = None) -> Form:
    """The short summary and two questions on top; "Show details" folds open the whole
    list: size per top folder, every folder and file with a box, the MCP servers."""
    fields: list[FormField] = []
    memory = memory_files(result)
    if memory:
        fields.append(FormField(
            name="memory", kind="choice", required=False,
            label=f"Claude Code memory files ({memory})",
            help="Notes Claude Code wrote for itself per project "
                 "(~/.claude/projects/*/memory). If you keep its built-in memory off on "
                 "purpose, they are old: leave them.",
            default="keep", choices=(
                Choice(value="keep", label="Leave them on this computer (recommended)"),
                Choice(value="move", label="Move them to the server too"))))
    cloud = len(result.of("cloud_placeholder"))
    if cloud:
        fields.append(FormField(
            name="cloud", kind="choice", required=False,
            label=f"Files only in iCloud or OneDrive ({cloud})",
            help="These files are in the cloud but not downloaded to this computer, so "
                 "they cannot be read. Downloading needs internet and takes up to 5 "
                 "minutes; whatever is still not here after that is skipped.",
            default="download", choices=(
                Choice(value="download", label="Download them first, then move them"),
                Choice(value="skip", label="Skip them (they stay where they are)"))))
    nodes = nodes or []
    group = None
    if nodes:
        files = sum(n.files for n in nodes)
        size = sum(n.bytes for n in nodes)
        group = f"Show details: all {files} files ({human_size(size)}) and MCP servers"
        fields.append(FormField(
            name="sizes", kind="info", label="Size by folder", view="bars", group=group,
            items=tuple(Item(label=n.label[:200], weight=n.bytes,
                             detail=f"{n.files} files, {human_size(n.bytes)}")
                        for n in sorted(nodes, key=lambda n: -n.bytes))))
        choices = tree.choices(nodes)
        fields.append(FormField(
            name=TREE_FIELD, kind="multi_choice", required=False, view="tree",
            group=group, label="Files that move",
            help="Everything is ticked. Untick a folder to leave all of it on this "
                 "computer, or open it and untick single files. Unticked files are not "
                 "read, uploaded or moved to the Trash.",
            choices=choices, default=tuple(c.value for c in choices)))
    mcps = _mcp_items(result)
    if mcps:
        fields.append(FormField(
            name="mcps", kind="info", view="status", label="MCP servers in your AI apps",
            group=group,
            help="You choose where each one runs a few steps later (your server or this "
                 "computer).", items=mcps))
    ask = "Two choices:" if memory and cloud else (
        "One choice:" if memory or cloud else "Check the list if you like.")
    return Form(id=CHOICES_FORM, phase="scan", title="What moves to your server",
                intro=found_lines(result) + " Notes, skills, instructions and MCP "
                      f"settings move; chat transcripts never do. {ask}",
                fields=tuple(fields), submit="Continue")


def check_form(nodes: list[tree.Node], skip: tuple[str, ...]) -> Form:
    """Shown only when the owner unticked something: the result in plain numbers."""
    mv, mb, lv, lb = tree.counts(nodes, skip)
    names = ", ".join(s.rsplit("/", 1)[-1] for s in skip[:6])
    more = f" and {len(skip) - 6} more" if len(skip) > 6 else ""
    moves = "moves" if mv == 1 else "move"
    stays = "stays" if lv == 1 else "stay"
    return Form(id=CHECK_FORM, phase="scan", title="Check your choice",
                intro=f"{_n(mv, 'file')} ({human_size(mb)}) {moves} to your server.\n"
                      f"{_n(lv, 'file')} ({human_size(lb)}) {stays} only on this "
                      f"computer: {names}{more}.",
                fields=(FormField(name="next", kind="choice", label="Is this right?",
                                  default="ok", required=False, choices=(
                                      Choice(value="ok", label="Yes, continue"),
                                      Choice(value="change", label="No, let me change it"))),),
                submit="Continue")


@dataclass
class ScanPhase:
    env: Mapping[str, str]
    selfmcp_dir: Path
    reader: Callable[[OsName], HostReader] = field(default=lambda os_name: HostReader(
        os=os_name))
    extra_vaults: tuple[Path, ...] = ()
    max_rescans: int = 5
    runner: CommandRunner = field(default_factory=SubprocessRunner)
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    id: PhaseId = "scan"
    last: ScanResult | None = field(default=None, repr=False)

    def check(self, state: InstallState) -> bool:
        return state.scan is not None and (self.selfmcp_dir / state.scan.findings_file).is_file()

    def _scan(self, os_name: OsName, opts: ScanOptions) -> ScanResult:
        return scan(os_name, self.env, reader=self.reader(os_name),
                    extra_vaults=self.extra_vaults, options=opts)

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        result: ScanResult | None = None
        saved = load_options(self.selfmcp_dir)
        opts = saved or ScanOptions()
        for attempt in range(self.max_rescans + 1):
            ui.progress("Scanning this computer for notes, skills and MCP settings")
            result = self._scan(state.os, opts)
            if not result.of("permission_denied") or attempt == self.max_rescans:
                break
            answers = await ui.ask(denied_form(result))
            if (answers.picked("next") or ("rescan",))[0] == "skip":
                break
        assert result is not None
        if saved is None:
            opts = await self._choose(result, ui, state.os)
            save_options(self.selfmcp_dir, opts)
            if opts.cloud == "download" and result.of("cloud_placeholder"):
                await self._download(state.os, result, ui)
            result = self._scan(state.os, opts)
        self.last = result
        counts = result.counts()
        ui.progress("Found " + ", ".join(f"{n} {k.replace('_', ' ')}"
                                         for k, n in counts.items()))
        write_own_file(self.selfmcp_dir / FINDINGS_FILE,
                      "\n".join(result.public_lines()) + "\n")
        return state.touch(scan=result.summary(FINDINGS_FILE))

    async def _choose(self, result: ScanResult, ui: WizardBridge,
                      os_name: OsName) -> ScanOptions:
        rd = self.reader(os_name)
        nodes = tree.build_tree(result, rd.size)
        form = choices_form(result, nodes)
        if not form.fields:
            return ScanOptions()
        names = {f.name for f in form.fields}
        while True:
            ans = await ui.ask(form)
            memory = (ans.picked("memory") or ("keep",))[0] if "memory" in names else "keep"
            cloud = (ans.picked("cloud") or ("download",))[0] if "cloud" in names \
                else "skip"
            skip: tuple[str, ...] = ()
            if TREE_FIELD in names and ans.values.get(TREE_FIELD) is not None:
                skip = tree.skips(nodes, set(ans.picked(TREE_FIELD)))
            if skip:
                ui.progress(f"Leaving {len(skip)} folder(s) or file(s) on this computer")
                check = await ui.ask(check_form(nodes, skip))
                if (check.picked("next") or ("ok",))[0] == "change":
                    form = form.model_copy(update={"fields": tuple(
                        f.model_copy(update={"default": ans.values.get(f.name, f.default)})
                        if f.kind in ("choice", "multi_choice") else f
                        for f in form.fields)})
                    continue
            return ScanOptions(include_memory=memory == "move",
                               cloud="download" if cloud == "download" else "skip",
                               skip=skip)

    async def _download(self, os_name: OsName, result: ScanResult,
                        ui: WizardBridge) -> None:
        rd = self.reader(os_name)
        paths = [f.source_path for f in result.of("cloud_placeholder")]
        ui.progress(f"Downloading {len(paths)} cloud file(s) (up to 5 minutes)")
        rep = await hydrate(paths, os_name, self.runner, still_placeholder=rd.is_placeholder,
                            sleep=self.sleep, progress=ui.progress)
        if rep.problem:
            ui.progress(rep.problem)
        ui.progress(f"Downloaded {rep.downloaded} cloud file(s)"
                    + (f"; {len(rep.left)} are still only in the cloud and are skipped"
                       if rep.left else ""))
