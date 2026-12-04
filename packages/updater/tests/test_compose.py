"""The compose ports with a scripted ``docker``: exact commands, pins in ``.env``, the
updater never in ``up``, secrets only on stdin, the health gate's retries."""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from selfmcp_core.contracts.updater import HEALTH_CHECKS, Maintenance
from selfmcp_updater.compose import (
    Compose,
    ComposeAppOps,
    ComposeMigrator,
    ComposeSnapshots,
    ComposeStack,
    Result,
    run_exec,
    run_stream,
)
from selfmcp_updater.driver import StepFailed
from selfmcp_updater.ports import HealthProbe

pytestmark = pytest.mark.m6

SERVICES = b"postgres\nmigrate\napp\nworker\ncaddy\norchestrator\nupdater\n"


@dataclass
class Script:
    calls: list[tuple[list[str], dict[str, str], bytes | None]] = field(default_factory=list)
    answers: list[tuple[str, Result]] = field(default_factory=list)  # (argv substring, result)

    async def __call__(self, argv: Sequence[str], env: Mapping[str, str] | None,
                       stdin: bytes | None, limit_s: float, cwd: Path | None) -> Result:
        self.calls.append((list(argv), dict(env or {}), stdin))
        line = " ".join(argv)
        if "config --services" in line:
            return Result(0, SERVICES, "")
        for i, (needle, res) in enumerate(self.answers):
            if needle in line:
                self.answers.pop(i)
                return res
        return Result(0, b"{}", "")

    async def stream(self, argv: Sequence[str], stdin_path: Path | None,
                     stdout_fd: int | None, limit_s: float, cwd: Path | None) -> Result:
        data = stdin_path.read_bytes() if stdin_path is not None else None  # noqa: ASYNC240
        res = await self(argv, None, data, limit_s, cwd)
        if stdout_fd is not None:
            os.write(stdout_fd, res.out)
        return Result(res.code, b"", res.err)

    def lines(self) -> list[str]:
        return [" ".join(a) for a, _, _ in self.calls if "config --services" not in " ".join(a)]


def make(tmp_path: Path) -> tuple[Compose, Script]:
    (tmp_path / ".env").write_text("# kept\nSELFMCP_APP_IMAGE=selfmcp-app:dev\nOTHER=1\n")
    s = Script()
    return Compose(tmp_path, exec_=s, stream_=s.stream), s


async def test_up_pins_env_and_never_touches_the_updater(tmp_path: Path) -> None:
    c, s = make(tmp_path)
    imgs = {"app": "r.example/app@sha256:" + "a" * 64,
            "orchestrator": "r.example/app@sha256:" + "a" * 64,
            "updater": "r.example/upd@sha256:" + "b" * 64, "unknown": "x@sha256:" + "c" * 64}
    await ComposeStack(c).up(imgs, recreate_vaultd=False)
    env = (tmp_path / ".env").read_text()
    assert "SELFMCP_APP_IMAGE=r.example/app@sha256:" + "a" * 64 in env
    assert "SELFMCP_ORCHESTRATOR_IMAGE=" in env and "OTHER=1" in env and "# kept" in env
    assert "SELFMCP_UPDATER_IMAGE" not in env
    up = s.lines()[-1]
    assert up.startswith("docker compose up -d --no-build ")
    assert "updater" not in up.split() and "app" in up.split()


async def test_pull_by_digest_and_maintenance_via_psql_stdin(tmp_path: Path) -> None:
    c, s = make(tmp_path)
    st = ComposeStack(c)
    await st.pull({"app": "r/app@sha256:" + "a" * 64, "x": "r/app@sha256:" + "a" * 64})
    assert s.lines() == ["docker pull --quiet r/app@sha256:" + "a" * 64]
    await st.set_maintenance(Maintenance(on=True, reason="update"))
    argv, _, stdin = s.calls[-1]
    assert argv[:5] == ["docker", "compose", "exec", "-T", "postgres"]
    assert stdin is not None and b"INSERT INTO settings" in stdin
    assert any(a.startswith("v=") and '"on": true' in a for a in argv)
    await st.stop_for_update()
    assert s.lines()[-1] == "docker compose stop worker"


async def test_snapshot_dump_and_restore(tmp_path: Path) -> None:
    c, s = make(tmp_path)
    s.answers.append(("pg_dump", Result(0, b"PGDMP-fake", "")))
    s.answers.append(("pg_restore --list", Result(0, b"", "")))
    snaps = ComposeSnapshots(c, tmp_path / "snaps")
    sid = await snaps.dump("pre-update-2")
    f = tmp_path / "snaps" / f"{sid}.dump"
    assert f.read_bytes() == b"PGDMP-fake"
    if sys.platform != "win32":
        assert f.stat().st_mode & 0o777 == 0o600
    assert "pg_restore --list" in s.lines()[-1]  # the archive was read back
    await snaps.restore(sid)
    stop, restore = s.lines()[-2:]
    assert stop.startswith("docker compose stop ") and "postgres" not in stop.split()
    assert "updater" not in stop.split()
    assert "pg_restore" in restore and "--single-transaction" in restore
    assert s.calls[-1][2] == b"PGDMP-fake"
    with pytest.raises(ValueError):
        await snaps.restore("../../etc/passwd")


async def test_migrator_expand_check_and_upgrade_with_the_new_image(tmp_path: Path) -> None:
    c, s = make(tmp_path)
    m = ComposeMigrator(c)
    assert await m.expand_only_violations("r/app@sha256:" + "a" * 64, "0009_x") == []
    assert "--network none" in s.lines()[-1] and "expand-check --from 0009_x" in s.lines()[-1]
    s.answers.append(("expand-check", Result(1, b"", "warning: x\n0011_y.py:3: drop_table\n")))
    assert await m.expand_only_violations("img", "0009_x") == ["0011_y.py:3: drop_table"]
    s.answers.append(("expand-check", Result(125, b"", "no such image")))
    with pytest.raises(RuntimeError):
        await m.expand_only_violations("img", "0009_x")
    await m.upgrade("r/app@sha256:" + "d" * 64, "0010_m6_ops_history")
    argv, env, _ = s.calls[-1]
    assert " ".join(argv) == "docker compose run --rm --no-deps -T migrate"
    assert env == {"SELFMCP_APP_IMAGE": "r/app@sha256:" + "d" * 64}


async def test_app_ops_secrets_only_on_stdin(tmp_path: Path) -> None:
    c, s = make(tmp_path)
    ops = ComposeAppOps(c)
    s.answers.append(("health-prepare", Result(0, json.dumps({
        "static_token": "tok-value", "oauth": {"client_id": "c", "client_secret": "cs",
                                               "refresh_token": "rt"},
        "connections": ["a", "b"], "services": ["u_burst"]}).encode(), "")))
    probe = await ops.prepare_health()
    assert probe.static_token == "tok-value" and probe.services == ["u_burst"]
    await ops.cleanup_health(probe)
    for argv, _, _ in s.calls:
        assert "tok-value" not in " ".join(argv) and "rt" not in argv
    assert json.loads(s.calls[-1][2] or b"{}") == {"connections": ["a", "b"]}
    s.answers.append(("runners stop", Result(0, b'{"stopped": ["u_echo"]}', "")))
    assert list(await ops.stop_runners()) == ["u_echo"]


def _report(ok: set[str], rt: str | None = None) -> bytes:
    d: dict[str, Any] = {"results": [{"name": n, "ok": n in ok, "detail": ""}
                                     for n in HEALTH_CHECKS]}
    if rt:
        d["refresh_token"] = rt
    return json.dumps(d).encode()


async def test_health_gate_retries_then_passes_and_keeps_the_rotated_token(
        tmp_path: Path) -> None:
    c, s = make(tmp_path)
    ops = ComposeAppOps(c, retry_every=0.0)
    s.answers += [("ops health", Result(1, b"", "service app is not running")),
                  ("ops health", Result(0, _report({"healthz"}, "rt2"), "")),
                  ("ops health", Result(0, _report(set(HEALTH_CHECKS), "rt3"), ""))]
    probe = HealthProbe(static_token="t", oauth={"client_id": "c", "client_secret": "s",
                                                 "refresh_token": "rt1"})
    report = await ops.health_gate(probe).run()
    assert report.ok
    sent = [json.loads(st or b"{}")["oauth"]["refresh_token"] for a, _, st in s.calls
            if "health" in a]
    assert sent == ["rt1", "rt1", "rt2"]
    assert probe.oauth and probe.oauth["refresh_token"] == "rt3"


async def test_health_gate_gives_up_after_the_budget(tmp_path: Path) -> None:
    c, s = make(tmp_path)
    ops = ComposeAppOps(c, health_budget=timedelta(seconds=0.05), retry_every=0.01)
    for _ in range(50):
        s.answers.append(("ops health", Result(0, _report({"healthz"}), "")))
    report = await ops.health_gate(HealthProbe()).run()
    assert not report.ok and "oauth_refresh" in report.failed()


async def test_failed_or_unreadable_dump_is_set_aside_not_deleted(tmp_path: Path) -> None:
    c, s = make(tmp_path)
    snaps = ComposeSnapshots(c, tmp_path / "snaps")
    s.answers.append(("pg_dump", Result(0, b"not an archive", "")))
    with pytest.raises(RuntimeError, match="custom-format"):
        await snaps.dump("pre-update-3")
    s.answers += [("pg_dump", Result(0, b"PGDMP-cut", "")),
                  ("pg_restore --list", Result(1, b"", "unexpected end of file"))]
    with pytest.raises(RuntimeError, match="exited 1"):
        await snaps.dump("pre-update-3b")
    left = sorted(p.name for p in (tmp_path / "snaps").iterdir())
    assert len(left) == 2 and all(n.endswith(".dump.failed") for n in left)


async def test_run_stream_has_no_cap(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX tools")
    big = 6_000_000  # over run_exec's 4 MiB cap
    capped = await run_exec(["head", "-c", str(big), "/dev/zero"], None, None, 30, None)
    assert len(capped.out) < big  # why dumps never go through run_exec
    out = tmp_path / "big"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        res = await run_stream(["head", "-c", str(big), "/dev/zero"], None, fd, 30, None)
    finally:
        os.close(fd)
    assert res.code == 0 and out.stat().st_size == big
    res = await run_stream(["wc", "-c"], out, None, 30, None)
    assert res.code == 0


FAKE_DOCKER = """#!/bin/sh
# stands in for `docker compose ...` in the stack folder
case "$*" in
  *"config --services"*) printf 'postgres\\napp\\nupdater\\n' ;;
  *"pg_dump"*) printf 'PGDMP'; head -c 6000000 /dev/zero ;;
  *"pg_restore --list"*) n=$(wc -c | tr -d ' '); [ "$n" -eq 6000005 ] || exit 3 ;;
  *"pg_restore"*) cat > "$RESTORED" ;;
  *"stop"*) : ;;
  *) exit 9 ;;
esac
"""


async def test_large_dump_round_trip_through_the_real_streams(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A database over 4 MiB: the dump is complete on disk and restored byte for byte."""
    if sys.platform == "win32":
        pytest.skip("POSIX shell")
    docker = tmp_path / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("RESTORED", str(tmp_path / "restored"))
    snaps = ComposeSnapshots(Compose(tmp_path, docker=str(docker)), tmp_path / "snaps")
    sid = await snaps.dump("pre-update-9")
    dump = tmp_path / "snaps" / f"{sid}.dump"
    assert dump.stat().st_size == 6_000_005
    await snaps.restore(sid)
    assert (tmp_path / "restored").stat().st_size == 6_000_005


async def test_rollback_unpins_components_the_release_added(tmp_path: Path) -> None:
    c, _ = make(tmp_path)
    (tmp_path / ".env").write_text("SELFMCP_APP_IMAGE=new\nSELFMCP_RUNNER_NODE_IMAGE=new\n"
                                   "SELFMCP_UPDATER_IMAGE=keep\nOTHER=1\n")
    await ComposeStack(c).up({"app": "old"}, recreate_vaultd=False,
                             unpin=["runner-node", "updater"])
    env = (tmp_path / ".env").read_text()
    assert "SELFMCP_APP_IMAGE=old" in env and "RUNNER_NODE" not in env
    assert "SELFMCP_UPDATER_IMAGE=keep" in env and "OTHER=1" in env


async def test_up_failure_is_the_release_only_when_its_containers_fail(
        tmp_path: Path) -> None:
    c, s = make(tmp_path)
    st = ComposeStack(c)
    s.answers += [("up -d", Result(1, b"", "dependency failed to start: app is unhealthy")),
                  ("ps -a", Result(0, b'{"Service":"app","State":"running","Health":'
                                      b'"unhealthy","ExitCode":0}\n{"Service":"migrate",'
                                      b'"State":"exited","ExitCode":0}\n', ""))]
    with pytest.raises(StepFailed) as e:
        await st.up({"app": "x"}, recreate_vaultd=False)
    assert e.value.release_fault and "app" in str(e.value)
    s.answers += [("up -d", Result(1, b"", "no space left on device")),
                  ("ps -a", Result(0, b"[]", ""))]
    with pytest.raises(RuntimeError) as e2:
        await st.up({"app": "x"}, recreate_vaultd=False)
    assert not getattr(e2.value, "release_fault", False)


async def test_current_head_reads_alembic_version(tmp_path: Path) -> None:
    c, s = make(tmp_path)
    m = ComposeMigrator(c)
    s.answers.append(("alembic_version", Result(0, b"0010_m6_ops_history\n", "")))
    assert await m.current_head() == "0010_m6_ops_history"
    s.answers.append(("alembic_version", Result(2, b"", "could not connect")))
    assert await m.current_head() is None
