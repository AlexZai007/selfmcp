"""What moves (ADR 0103): Claude Code memory off by default with a toggle, cloud
placeholders downloaded first (bounded, never hanging) or skipped, client configs no
filter input, a big ``~/.claude.json`` still read for its MCP entries."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from selfmcp_installer.clients.system import CommandResult
from selfmcp_installer.filter.plan import text_files
from selfmcp_installer.scan import HostReader, ScanPhase, scan
from selfmcp_installer.scan.cloud import hydrate
from selfmcp_installer.scan.options import ScanOptions, load_options
from selfmcp_installer.scan.phase import CHOICES_FORM
from selfmcp_installer.testing import FakeWizard, materialize, new_state


class Runner:
    def __init__(self, on_run: Any = None) -> None:
        self.calls: list[list[str]] = []
        self.on_run = on_run

    def which(self, program: str) -> str | None:
        return f"/usr/bin/{program}"

    def run(self, argv: Any, *, timeout: float = 120.0) -> CommandResult:
        self.calls.append(list(argv))
        assert timeout <= 20
        if self.on_run:
            self.on_run(Path(argv[-1]))
        return CommandResult(0, "", "")


async def _nosleep(_s: float) -> None:
    return None


def _phase(fx: Any, tmp: Path, cloud: set[Path], runner: Runner) -> ScanPhase:
    return ScanPhase(fx.env, tmp / "selfmcp", reader=lambda o: HostReader(
        os=o, placeholder=lambda p: p in cloud), runner=runner, sleep=_nosleep)


def test_defaults_keep_memory_and_download_cloud_files(tmp_path: Path) -> None:
    fx = materialize("macos", tmp_path / "fx", images=False)
    note = fx.path(fx.expected["vaults"][1]["path"]) / "2026-01-05.md"
    cloud = {note}
    runner = Runner(on_run=lambda p: cloud.discard(p))  # the OS downloads it
    phase = _phase(fx, tmp_path, cloud, runner)
    ui = FakeWizard(answers={CHOICES_FORM: {}})
    asyncio.run(phase.run(new_state("macos"), ui))
    (form,) = ui.asked
    names = {f.name: f for f in form.fields}
    assert names["memory"].default == "keep" and names["cloud"].default == "download"
    assert "Found: 2 Obsidian vaults" in (form.intro or "")
    assert runner.calls == [["/usr/bin/brctl", "download", str(note)]]
    assert phase.last is not None
    assert not phase.last.of("claude_memory") and not phase.last.of("cloud_placeholder")
    assert any(f.source_path == note for f in phase.last.of("note_file"))
    assert load_options(tmp_path / "selfmcp") == ScanOptions(False, "download")


def test_move_memory_and_skip_cloud(tmp_path: Path) -> None:
    fx = materialize("macos", tmp_path / "fx", images=False)
    note = fx.path(fx.expected["vaults"][1]["path"]) / "2026-01-05.md"
    runner = Runner()
    phase = _phase(fx, tmp_path, {note}, runner)
    ui = FakeWizard(answers={CHOICES_FORM: {"memory": "move", "cloud": "skip"}})
    asyncio.run(phase.run(new_state("macos"), ui))
    assert phase.last is not None and runner.calls == []
    assert len(phase.last.of("claude_memory")) == len(fx.expected["content"]["memory"])
    assert [f.source_path for f in phase.last.of("cloud_placeholder")] == [note]
    # a resumed install is not asked again and scans the same way
    ui2 = FakeWizard(answers={})
    asyncio.run(_phase(fx, tmp_path, {note}, runner).run(new_state("macos"), ui2))
    assert ui2.asked == []


def test_download_never_hangs(tmp_path: Path) -> None:
    stub = tmp_path / ".Big.md.icloud"
    stub.write_text("")
    t = [0.0]

    async def sleep(s: float) -> None:
        t[0] += s

    rep = asyncio.run(hydrate([stub], "macos", Runner(), still_placeholder=lambda _p: True,
                              sleep=sleep, deadline_s=30, clock=lambda: t[0]))
    assert rep.asked == 1 and rep.downloaded == 0 and rep.left == [tmp_path / "Big.md"]
    assert t[0] >= 30


def test_client_configs_are_no_filter_input_and_big_configs_are_read(tmp_path: Path) -> None:
    fx = materialize("macos", tmp_path / "fx", images=False)
    cfg = fx.home / ".claude.json"
    data = json.loads(cfg.read_text())
    data["projects"]["/x"] = {"history": ["y" * 1000] * 6000}  # ~6 MB of project state
    cfg.write_text(json.dumps(data))
    res = scan("macos", fx.env, reader=HostReader(os="macos"))
    assert len([f for f in res.of("mcp_entry")
                if f.payload["client"] == "claude_code"]) == 9
    rels = [r for r, _ in text_files(res)]
    assert not [r for r in rels if r.endswith((".claude.json", "mcp.json", "config.toml",
                                               "claude_desktop_config.json"))]


def test_opencode_entries_are_found(tmp_path: Path) -> None:
    fx = materialize("macos", tmp_path / "fx", images=False)
    res = scan("macos", fx.env, reader=HostReader(os="macos"))
    oc = {f.payload["name"]: f.payload for f in res.of("mcp_entry")
          if f.payload["client"] == "opencode"}
    assert set(oc) == {"notes-remote", "context7"}
    assert oc["context7"]["scope"] == "opencode"
    assert oc["context7"]["entry"]["command"][0] == "npx"
