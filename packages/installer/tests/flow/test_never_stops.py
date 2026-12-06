"""Owner rule after the first real install (2026-12-06): the installer finishes to the end
no matter what. A bug in a phase is a recorded problem, not a dead process; a paused step
offers Retry and Skip; ``resume --retry-problems`` runs the steps with problems again."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner
from wizard_fakes import mac_host

from selfmcp_installer import cli
from selfmcp_installer.contracts import PHASE_ORDER
from selfmcp_installer.contracts.phase import PROBLEMS_KEY, RETRY_KEY, reopen_problems
from selfmcp_installer.daemon import Daemon, FlowContext, SelfmcpHome, read_status
from selfmcp_installer.progress import ProblemLog, report_problem
from selfmcp_installer.testing import FakeWizard, ScriptedPhase, new_state

pytestmark = pytest.mark.m5


def ctx_for(tmp_path: Path) -> FlowContext:
    host = mac_host(tmp_path)
    home = SelfmcpHome.of(host)
    home.ensure()
    return FlowContext(host=host, home=home, installer_version="0.1.0.dev0")


def all_phases(**over: Any) -> list[Any]:
    return [over.get(p, ScriptedPhase(p)) for p in PHASE_ORDER]


class Boom(ScriptedPhase):
    async def run(self, state: Any, ui: Any) -> Any:
        self.runs += 1
        raise ValueError("backup would hold a secret value")


class OneBadFile(ScriptedPhase):
    async def run(self, state: Any, ui: Any) -> Any:
        self.runs += 1
        report_problem(ui, item="vaults/Main/a very long note.md",
                       reason="not uploaded (server refused (HTTP 500))")
        return state


async def test_a_crashing_phase_is_recorded_and_the_install_finishes(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    boom = Boom("clients")
    d = Daemon(ctx, FakeWizard(), all_phases(clients=boom), poll=0.01, idle_limit=0.05)
    out = await d.run(new_state())
    assert out.done  # the phases after it ran too
    rec = out.phases["clients"]
    assert rec.status == "skipped" and "ValueError" in (rec.message or "")
    assert rec.detail[PROBLEMS_KEY] == 1
    (p,) = d.problems()
    assert "Connect your AI apps" in p.item and "backup would hold" in p.reason
    assert "--retry-problems" in p.fix
    assert "unexpected error" in ctx.home.log_path.read_text()


async def test_a_crash_in_a_step_the_others_need_pauses_instead(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    d = Daemon(ctx, FakeWizard(), all_phases(owner=Boom("owner")), poll=0.01,
               idle_limit=0.05)
    out = await d.run(new_state())
    assert not out.done and out.phases["owner"].status == "failed"
    assert read_status(ctx.home).startswith("FAILED: owner: unexpected error")


async def test_item_problems_are_counted_on_the_phase(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    d = Daemon(ctx, FakeWizard(), all_phases(upload=OneBadFile("upload")), poll=0.01,
               idle_limit=0.05)
    out = await d.run(new_state())
    assert out.done and out.phases["upload"].detail[PROBLEMS_KEY] == 1
    (p,) = ProblemLog(ctx.home.root, str(out.install_id)).all()
    assert p.phase == "upload" and "HTTP 500" in p.reason


async def test_skip_moves_on_and_lists_the_skipped_step(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    ctx.home.write_pid(os.getpid())
    bad = ScriptedPhase("upload", outcome="failed", message="your server did not answer")
    d = Daemon(ctx, FakeWizard(), all_phases(upload=bad), poll=0.01, idle_limit=5)
    task = asyncio.create_task(d.run(new_state()))
    for _ in range(300):
        if d.paused == "upload":
            break
        await asyncio.sleep(0.01)
    assert d.can_skip()
    d.request_skip()
    out = await asyncio.wait_for(task, 5)
    assert out.done and out.phases["upload"].status == "skipped"
    assert "skipped by you" in (out.phases["upload"].message or "")
    assert [p.item for p in d.problems()] == ["Step skipped: Upload your notes"]


async def test_steps_the_others_need_cannot_be_skipped(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    bad = ScriptedPhase("provision", outcome="failed", message="ssh refused")
    d = Daemon(ctx, FakeWizard(), all_phases(provision=bad), poll=0.01, idle_limit=0.3)
    task = asyncio.create_task(d.run(new_state()))
    for _ in range(100):
        if d.paused == "provision":
            break
        await asyncio.sleep(0.01)
    assert d.paused == "provision" and not d.can_skip()
    d.request_skip()  # ignored
    out = await asyncio.wait_for(task, 5)
    assert out.phases["provision"].status == "failed"


async def test_retry_problems_reopens_only_those_steps_and_skips_check(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    up = OneBadFile("upload")
    d = Daemon(ctx, FakeWizard(), all_phases(upload=up, clients=Boom("clients")),
               poll=0.01, idle_limit=0.05)
    out = await d.run(new_state())
    again_state, again = reopen_problems(out)
    assert again == ["upload", "clients"]
    assert again_state.phases["upload"].detail[RETRY_KEY] is True
    # "check" says the upload holds, but a retry must run it anyway
    fixed = ScriptedPhase("upload", satisfied=True)
    d2 = Daemon(ctx, FakeWizard(), all_phases(upload=fixed), poll=0.01, idle_limit=0.05)
    out2 = await d2.run(again_state)
    assert out2.done and fixed.runs == 1
    assert RETRY_KEY not in out2.phases["upload"].detail
    assert PROBLEMS_KEY not in out2.phases["upload"].detail


def test_resume_retry_problems_command(tmp_path: Path, monkeypatch: Any) -> None:
    host = mac_host(tmp_path)
    calls: list[Any] = []
    monkeypatch.setattr(cli, "host_factory", lambda: host)
    monkeypatch.setattr(cli, "spawner", lambda *a, **k: calls.append(k) or 1)
    home = SelfmcpHome.of(host)
    home.ensure()
    st = new_state()
    for p in PHASE_ORDER:
        st = st.with_phase(p, status="done")
    st = st.with_phase("upload", detail={PROBLEMS_KEY: 2})
    home.save(st)
    ProblemLog(home.root, str(st.install_id)).add("a.md", "refused")
    r = CliRunner().invoke(cli.app, ["resume", "--retry-problems"])
    assert r.exit_code == 0, r.output
    assert "Running again: upload" in r.output and len(calls) == 1
    saved = home.load()
    assert saved is not None and saved.phases["upload"].status == "pending"
    assert ProblemLog(home.root, str(st.install_id)).all() == []  # archived, not deleted
    assert list(home.root.glob("problems.*.jsonl"))
    r = CliRunner().invoke(cli.app, ["resume"])
    assert len(calls) == 2
