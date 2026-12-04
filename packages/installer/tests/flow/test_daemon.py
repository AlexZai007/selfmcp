"""The daemon loop: one ``step`` at a time, saved after each, NEEDS_USER while the owner
is needed, retry by the wizard or ``resume``, the server copy, the phase providers."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from wizard_fakes import mac_host, token_like, windows_host

from selfmcp_installer.contracts import PHASE_ORDER, Form, FormField
from selfmcp_installer.contracts.state import ClientRewrite, load_state
from selfmcp_installer.daemon import (
    STOPPED_HINT,
    Daemon,
    FlowContext,
    SelfmcpHome,
    collect_phases,
    read_status,
    spawn_daemon,
    wait_status,
)
from selfmcp_installer.testing import FakeWizard, ScriptedPhase, new_state

pytestmark = pytest.mark.m5


def ctx_for(tmp_path: Path, **kw: Any) -> FlowContext:
    host = kw.pop("host", None) or mac_host(tmp_path)
    home = SelfmcpHome.of(host)
    home.ensure()
    return FlowContext(host=host, home=home, installer_version="0.1.0.dev0", **kw)


def all_phases(**over: ScriptedPhase) -> list[ScriptedPhase]:
    return [over.get(p, ScriptedPhase(p)) for p in PHASE_ORDER]


class MemoryServer:
    def __init__(self, data: dict[str, Any] | None = None, fail: bool = False) -> None:
        self.data, self.fail, self.pushes = data, fail, 0

    async def pull(self) -> dict[str, Any] | None:
        if self.fail:
            raise ConnectionError("down")
        return self.data

    async def push(self, data: Any) -> None:
        if self.fail:
            raise ConnectionError("down")
        self.pushes += 1
        self.data = json.loads(json.dumps(data))


async def test_run_to_done_saves_and_pushes(tmp_path: Path) -> None:
    server = MemoryServer()
    ctx = ctx_for(tmp_path, server_state=server)
    st = new_state()
    st = st.touch(clients=(ClientRewrite(client="cursor", config_path=str(tmp_path / "m.json")),))
    d = Daemon(ctx, FakeWizard(), all_phases(), poll=0.01, idle_limit=0.05)
    out = await d.run(st)
    assert out.done
    saved = ctx.home.load()
    assert saved is not None and saved.done
    assert server.pushes >= len(PHASE_ORDER)
    assert "config_path" not in server.data["clients"][0]  # server copy has no local paths
    assert "DONE" in ctx.home.log_path.read_text()


async def test_needs_user_waits_for_retry_then_finishes(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    ctx.home.write_pid(__import__("os").getpid())
    flaky = ScriptedPhase("provision", outcome="needs_user")
    d = Daemon(ctx, FakeWizard(), all_phases(provision=flaky), poll=0.01, idle_limit=5)
    st = new_state()
    ctx.home.save(st)  # `start` saves the state before it spawns the daemon
    task = asyncio.create_task(d.run(st))
    line = await wait_status(ctx.home, 3, poll=0.01)
    assert line == "NEEDS_USER: open ports 80 and 443 in your provider's firewall"
    flaky.outcome = "ok"
    ctx.home.request("retry")  # what `resume` does for a running daemon
    out = await asyncio.wait_for(task, 5)
    assert out.done and flaky.runs == 2
    assert read_status(ctx.home) == "DONE"


async def test_failed_phase_idles_out_and_status_says_failed(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    bad = ScriptedPhase("scan", outcome="failed", message="disk read error")
    d = Daemon(ctx, FakeWizard(), all_phases(scan=bad), poll=0.01, idle_limit=0.05)
    out = await d.run(new_state())
    assert out.phases["scan"].status == "failed"
    assert read_status(ctx.home) == "FAILED: scan: disk read error"


async def test_missing_phase_is_failed_not_done(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    phases = [p for p in all_phases() if p.id != "cleanup"]
    out = await Daemon(ctx, FakeWizard(), phases, poll=0.01, idle_limit=0.02).run(new_state())
    assert not out.done
    assert out.phases["cleanup"].status == "failed"
    assert out.phases["cleanup"].message == "phase not available"


async def test_open_form_shows_needs_user_in_status(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    ctx.home.write_pid(__import__("os").getpid())
    gate = asyncio.Event()
    seen: list[str] = []

    class AskingPhase(ScriptedPhase):
        async def run(self, state: Any, ui: Any) -> Any:
            form = Form(id="owner.x", phase="owner", title="Owner account",
                        fields=(FormField(name="ok", kind="confirm", label="ok"),))
            await ui.ask(form)
            return state

    class SlowWizard(FakeWizard):
        async def ask(self, form: Form) -> Any:
            seen.append(read_status(ctx.home))
            await gate.wait()
            return await super().ask(form)

    wiz = SlowWizard(answers={"owner.x": {"ok": True}})
    d = Daemon(ctx, wiz, all_phases(owner=AskingPhase("owner")), poll=0.01, idle_limit=1)
    task = asyncio.create_task(d.run(new_state()))
    while not seen:  # noqa: ASYNC110 - polls a list the fake fills
        await asyncio.sleep(0.01)
    gate.set()
    out = await task
    assert out.done
    assert seen[0].startswith("NEEDS_USER: finish the step \"Owner account\"")
    assert "selfmcp-install resume" in seen[0]


async def test_bridge_needs_user_overlays_and_resumes(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    ctx.home.write_pid(__import__("os").getpid())
    lines: list[str] = []

    class PortPhase(ScriptedPhase):
        async def run(self, state: Any, ui: Any) -> Any:
            await ui.needs_user("open port 443")
            return state

    async def watcher() -> None:
        while True:
            line = read_status(ctx.home)
            if line.startswith("NEEDS_USER"):
                lines.append(line)
                ctx.home.request("retry")
                return
            await asyncio.sleep(0.01)

    d = Daemon(ctx, FakeWizard(), all_phases(provision=PortPhase("provision")), poll=0.01,
               idle_limit=2)
    w = asyncio.create_task(watcher())
    out = await asyncio.wait_for(d.run(new_state()), 5)
    await w
    assert out.done and lines == ["NEEDS_USER: open port 443"]


async def test_resume_server_copy_wins(tmp_path: Path) -> None:
    local = new_state()
    ahead = local.with_phase("preflight", status="done").with_phase("wizard", status="done")
    server = MemoryServer(ahead.server_copy())
    ctx = ctx_for(tmp_path, server_state=server)
    pre = ScriptedPhase("preflight")
    d = Daemon(ctx, FakeWizard(), all_phases(preflight=pre), poll=0.01, idle_limit=0.02)
    out = await d.run(local)
    assert out.done and pre.runs == 0


async def test_unreachable_server_uses_local_copy(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path, server_state=MemoryServer(fail=True))
    out = await Daemon(ctx, FakeWizard(), all_phases(), poll=0.01, idle_limit=0.02).run(
        new_state())
    assert out.done
    assert "not reachable" in ctx.home.log_path.read_text()


async def test_server_copy_of_another_install_is_ignored(tmp_path: Path) -> None:
    other = new_state().with_phase("preflight", status="done")
    ctx = ctx_for(tmp_path, server_state=MemoryServer(other.server_copy()))
    pre = ScriptedPhase("preflight")
    await Daemon(ctx, FakeWizard(), all_phases(preflight=pre), poll=0.01,
                 idle_limit=0.02).run(new_state())
    assert pre.runs == 1


async def test_local_mode_skips_ssh(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    phases = [p for p in all_phases() if p.id != "ssh"]
    out = await Daemon(ctx, FakeWizard(), phases, poll=0.01, idle_limit=0.02).run(
        new_state(mode="local"))
    assert out.done and out.phases["ssh"].status == "skipped"


def test_status_when_daemon_died(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    assert read_status(ctx.home).startswith("FAILED: preflight: no install in progress")
    ctx.home.save(new_state())
    assert read_status(ctx.home) == f"FAILED: preflight: {STOPPED_HINT}"
    ctx.home.write_pid(__import__("os").getpid())
    assert read_status(ctx.home) == "RUNNING: preflight (1/13)"
    ctx.home.state_path.write_text("{not json")
    assert read_status(ctx.home).startswith("FAILED: preflight: install state is not valid")


async def test_wait_status_times_out_with_running(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    ctx.home.save(new_state())
    ctx.home.write_pid(__import__("os").getpid())
    assert await wait_status(ctx.home, 0.05, poll=0.01) == "RUNNING: preflight (1/13)"


class FakeProc:
    def __init__(self) -> None:
        self.pid = __import__("os").getpid()
        self.stdin = self
        self.buf = b""
        self.closed = False

    def write(self, b: bytes) -> None:
        self.buf += b

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("make_host", [mac_host, windows_host])
def test_spawn_passes_password_only_on_stdin(tmp_path: Path, make_host: Any) -> None:
    from pydantic import SecretStr

    host = make_host(tmp_path)
    home = SelfmcpHome.of(host)
    home.ensure()
    seen: dict[str, Any] = {}
    proc = FakeProc()

    def popen(argv: list[str], **kw: Any) -> FakeProc:
        seen["argv"], seen["kw"] = argv, kw
        return proc

    pw = "hunter2-" + "long-password"
    pid = spawn_daemon(home, password=SecretStr(pw), extra_args=["--no-browser"],
                       popen=popen)
    assert pid == proc.pid and proc.closed and proc.buf == pw.encode() + b"\n"
    assert pw not in " ".join(seen["argv"]) and "--password-stdin" in seen["argv"]
    assert "env" not in seen["kw"]
    if host.kind == "windows":
        assert "creationflags" in seen["kw"]
    else:
        assert seen["kw"]["start_new_session"] is True
    assert home.daemon_alive()
    assert pw not in home.state_path.read_text() if home.state_path.exists() else True


def test_collect_phases_providers_and_modes(tmp_path: Path, monkeypatch: Any) -> None:
    ctx = ctx_for(tmp_path)
    pkg = "selfmcp_installer.fakews"
    mod = types.ModuleType(f"{pkg}.phase_set")
    mod.phases = lambda c: [ScriptedPhase("scan"), ScriptedPhase("cleanup")]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, f"{pkg}.phase_set", mod)
    got = collect_phases(ctx, "cloud", providers=("fakews", "absent_ws"))
    assert [p.id for p in got] == ["wizard", "owner", "scan", "cleanup", "recovery_kit"]
    local = collect_phases(ctx, "local", providers=())
    assert [p.id for p in local] == ["preflight", "wizard", "provision", "owner",
                                     "recovery_kit"]


def test_collect_phases_does_not_hide_a_broken_provider(tmp_path: Path,
                                                        monkeypatch: Any) -> None:
    ctx = ctx_for(tmp_path)
    mod = types.ModuleType("selfmcp_installer.brokenws.phase_set")

    def boom(c: Any) -> list[Any]:
        raise RuntimeError("bug in provider")

    mod.phases = boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "selfmcp_installer.brokenws.phase_set", mod)
    with pytest.raises(RuntimeError):
        collect_phases(ctx, "cloud", providers=("brokenws",))


def test_state_file_is_loadable_after_run(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    asyncio.run(Daemon(ctx, FakeWizard(), all_phases(), poll=0.01, idle_limit=0.02).run(
        new_state("windows")))
    assert load_state(ctx.home.state_path.read_bytes()).os == "windows"


async def test_secret_shaped_phase_message_does_not_crash(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    leaky = ScriptedPhase("scan", outcome="needs_user",
                          message="use token " + token_like())
    out = await Daemon(ctx, FakeWizard(), all_phases(scan=leaky), poll=0.01,
                       idle_limit=0.02).run(new_state())
    assert out.phases["scan"].status == "failed"
    assert "looked like a secret" in (out.phases["scan"].message or "")
    assert "A1b2C3d4" not in ctx.home.state_path.read_text()


async def test_serve_runs_the_web_wizard_to_done(tmp_path: Path, monkeypatch: Any) -> None:
    import selfmcp_installer.daemon as dm

    ctx = ctx_for(tmp_path)
    ctx.home.save(new_state())
    seen: dict[str, Any] = {}

    def fake_collect(c: FlowContext, mode: str) -> list[ScriptedPhase]:
        seen["downloads"], seen["url"] = c.downloads, c.wizard_url
        return all_phases()

    monkeypatch.setattr(dm, "collect_phases", fake_collect)

    async def no_grace(self: Any, *, grace: float = 0.0) -> None:
        await orig_finish(self, grace=0.0)

    from selfmcp_installer.wizard.server import WebWizard

    orig_finish = WebWizard.finish
    monkeypatch.setattr(WebWizard, "finish", no_grace)
    out = await asyncio.wait_for(dm.serve(ctx, open_browser=False), 10)
    assert out is not None and out.done
    assert seen["downloads"] is not None
    assert seen["url"]().startswith("http://127.0.0.1:")


async def test_owner_progress_survives_a_later_sub_step_failure(tmp_path: Path) -> None:
    """TOTP fails after the phrase was confirmed: the retry must not rotate the phrase."""
    from wizard_fakes import GOOD_CODE, FakeOwnerApi, owner_script

    from selfmcp_installer.wizard.owner import OwnerPhase

    ctx = ctx_for(tmp_path)
    api = FakeOwnerApi()
    owner = OwnerPhase(lambda s: api, ctx.kit, checkpoint=lambda s: ctx.checkpoint(s)
                       if ctx.checkpoint else None)
    script = owner_script(api=api)
    script["owner.totp"] = {"code": "000000"}
    wiz = FakeWizard(answers=script)
    d = Daemon(ctx, wiz, all_phases(owner=owner), poll=0.01, idle_limit=0.05)  # type: ignore[arg-type]
    out = await d.run(new_state())
    assert out.phases["owner"].status == "needs_user"
    saved = ctx.home.load()
    assert saved is not None and saved.owner.recovery_retyped and saved.owner.passkeys == 2
    assert saved.phases["owner"].status == "needs_user"
    script["owner.totp"] = {"code": GOOD_CODE}
    d2 = Daemon(ctx, FakeWizard(answers=script), all_phases(owner=owner), poll=0.01,
                idle_limit=0.05)  # type: ignore[arg-type]
    done = await d2.run(saved)
    assert done.done and "rotate_recovery" not in api.calls
    assert api.calls.count("create_owner") == 1


async def test_run_phases_skips_a_mode_skipped_phase_without_a_provider() -> None:
    """ADR 0067 #4: ``ssh`` in Local mode needs no phase object."""
    from selfmcp_installer.contracts.phase import run_phases

    phases = [ScriptedPhase(p) for p in PHASE_ORDER if p != "ssh"]
    out = await run_phases(phases, new_state(mode="local"), FakeWizard())
    assert out.done and out.phases["ssh"].status == "skipped"
    cloud = await run_phases(phases, new_state(), FakeWizard())
    assert cloud.phases["ssh"].status == "failed"
