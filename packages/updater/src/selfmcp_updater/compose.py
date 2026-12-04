"""The real ports: Docker compose on the server, run by the updater container (ADR 0076).

The updater mounts the docker socket and the stack folder at the same path as on the host
(``SELFMCP_STACK_DIR``, default ``/opt/selfmcp``), so ``docker compose`` reads the same
files and ``.env`` as the installer wrote. Every command is an argument list (no shell).

- ``ComposeStack`` (``StackControl``): maintenance flag through ``psql`` in the postgres
  container (works even when the app is broken), ``stop worker``, ``pull`` by digest,
  image pins in ``.env`` + ``up -d`` of every service but the updater.
- ``ComposeSnapshots`` (``DbSnapshots``): ``pg_dump -Fc`` streamed straight into a 0600
  file on the updater volume (no cap, nothing held in memory: the updater has 128 MiB),
  checked with ``pg_restore --list``; restore streams the file into
  ``pg_restore --clean --single-transaction`` (ADR 0081 #1).
- ``ComposeMigrator`` (``Migrator``): ``selfmcp db expand-check`` in the new app image
  with no network, then the ``migrate`` one-shot with the new image; the database's
  head is read back with ``psql``.
- ``ComposeAppOps`` (``ports.AppOps``) and ``ExecHealthGate``: ``selfmcp ops ...`` in the
  app container; secrets travel on stdin, never on a command line.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from selfmcp_core.contracts.updater import (
    HEALTH_CHECKS,
    HEALTH_TIMEOUT,
    MAINTENANCE_SETTING_KEY,
    HealthReport,
    HealthResult,
    Maintenance,
    UpdateHistoryRow,
)
from selfmcp_core.scrub import scrub
from selfmcp_updater.driver import SELF_COMPONENT, StepFailed
from selfmcp_updater.ports import HealthProbe

# release component -> the compose interpolation variable that pins it
COMPONENT_ENV: Mapping[str, str] = {
    "app": "SELFMCP_APP_IMAGE",
    "orchestrator": "SELFMCP_ORCHESTRATOR_IMAGE",
    "vaultd": "SELFMCP_VAULTD_IMAGE",
    "updater": "SELFMCP_UPDATER_IMAGE",
    "backup": "SELFMCP_BACKUP_IMAGE",  # a one-shot (profile): the next nightly run uses it
    "runner-python": "SELFMCP_RUNNER_PYTHON_IMAGE",
    "runner-node": "SELFMCP_RUNNER_NODE_IMAGE",
    "egress-proxy": "SELFMCP_EGRESS_PROXY_IMAGE",
    "postgres": "SELFMCP_POSTGRES_IMAGE",
    "caddy": "SELFMCP_CADDY_IMAGE",
}
ENV_LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
OUT_CAP = 4 * 1024 * 1024


class CommandFailed(RuntimeError):
    def __init__(self, argv: Sequence[str], code: int, err: str) -> None:
        # only the subcommand, never values: argv carries no secrets, but keep it short
        what = " ".join(a for a in argv[:4] if not a.startswith("-"))
        super().__init__(f"`{what}` exited {code}: {scrub(err.strip())[-300:]}")
        self.code = code


@dataclass(frozen=True)
class Result:
    code: int
    out: bytes
    err: str


Exec = Callable[[Sequence[str], Mapping[str, str] | None, bytes | None, float, Path | None],
                Awaitable[Result]]
# argv, stdin from this file (or none), stdout into this fd (or discarded), limit, cwd
StreamExec = Callable[[Sequence[str], Path | None, int | None, float, Path | None],
                      Awaitable[Result]]


async def run_exec(argv: Sequence[str], env: Mapping[str, str] | None, stdin: bytes | None,
                   limit_s: float, cwd: Path | None) -> Result:
    full_env = dict(os.environ, **(env or {}))
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=full_env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), limit_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return Result(124, b"", f"timed out after {int(limit_s)} s")
    return Result(proc.returncode or 0, out[:OUT_CAP], err.decode("utf-8", "replace")[-8000:])


async def run_stream(argv: Sequence[str], stdin_path: Path | None, stdout_fd: int | None,
                     limit_s: float, cwd: Path | None) -> Result:
    """Large data never passes through Python: stdin is a file, stdout an fd; only
    stderr is read (its tail is kept)."""
    src = os.open(stdin_path, os.O_RDONLY) if stdin_path is not None else None
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=dict(os.environ),
            stdin=src if src is not None else asyncio.subprocess.DEVNULL,
            stdout=stdout_fd if stdout_fd is not None else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), limit_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return Result(124, b"", f"timed out after {int(limit_s)} s")
    finally:
        if src is not None:
            os.close(src)
    return Result(proc.returncode or 0, b"", err.decode("utf-8", "replace")[-8000:])


class Compose:
    """``docker compose`` in the stack folder (its ``.env`` and ``COMPOSE_FILE``)."""

    def __init__(self, stack_dir: Path | str, *, exec_: Exec = run_exec,
                 stream_: StreamExec = run_stream, docker: str = "docker") -> None:
        self.dir = Path(stack_dir)
        self.exec = exec_
        self.stream_exec = stream_
        self.docker = docker

    async def stream(self, *args: str, stdin_path: Path | None = None,
                     stdout_fd: int | None = None, limit_s: float = 1800,
                     check: bool = True) -> Result:
        """``docker compose ...`` with stdin from a file and stdout into an fd."""
        argv = [self.docker, "compose", *args]
        res = await self.stream_exec(argv, stdin_path, stdout_fd, limit_s, self.dir)
        if check and res.code != 0:
            raise CommandFailed(argv, res.code, res.err)
        return res

    async def docker_cmd(self, *args: str, stdin: bytes | None = None, limit_s: float = 600,
                         env: Mapping[str, str] | None = None, check: bool = True) -> Result:
        res = await self.exec([self.docker, *args], env, stdin, limit_s, self.dir)
        if check and res.code != 0:
            raise CommandFailed([self.docker, *args], res.code, res.err)
        return res

    async def __call__(self, *args: str, stdin: bytes | None = None, limit_s: float = 600,
                       env: Mapping[str, str] | None = None, check: bool = True) -> Result:
        return await self.docker_cmd("compose", *args, stdin=stdin, limit_s=limit_s, env=env,
                                     check=check)

    async def services(self) -> list[str]:
        res = await self("config", "--services", limit_s=60)
        return [s for s in res.out.decode().split() if s]

    # ---- .env pins
    @property
    def env_path(self) -> Path:
        return self.dir / ".env"

    def read_env(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if not self.env_path.exists():
            return out
        for line in self.env_path.read_text("utf-8").splitlines():
            m = ENV_LINE.match(line)
            if m:
                out[m[1]] = m[2]
        return out

    def pin(self, values: Mapping[str, str], *, remove: Sequence[str] = ()) -> None:
        """Set ``KEY=value`` lines in ``.env`` and drop the ``remove`` keys (atomic
        replace), keeping every other line."""
        lines = self.env_path.read_text("utf-8").splitlines() if self.env_path.exists() \
            else []
        todo = dict(values)
        drop = set(remove) - set(todo)
        kept: list[str] = []
        for line in lines:
            m = ENV_LINE.match(line)
            if m and m[1] in drop:
                continue
            if m and m[1] in todo:
                line = f"{m[1]}={todo.pop(m[1])}"
            kept.append(line)
        lines = kept + [f"{k}={v}" for k, v in todo.items()]
        tmp = self.env_path.with_name(".env.updater.tmp")
        st = self.env_path.stat() if self.env_path.exists() else None
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                     st.st_mode & 0o777 if st else 0o600)
        try:
            if st is not None and hasattr(os, "fchown") and os.geteuid() == 0:
                os.fchown(fd, st.st_uid, st.st_gid)  # the host's admin keeps reading it
            os.write(fd, ("\n".join(lines) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.env_path)


def pins_for(images: Mapping[str, str]) -> dict[str, str]:
    return {COMPONENT_ENV[k]: v for k, v in images.items() if k in COMPONENT_ENV}


class ComposeStack:
    def __init__(self, compose: Compose, *, self_service: str = "updater",
                 up_timeout: float = 1800) -> None:
        self.c = compose
        self.self_service = self_service
        self.up_timeout = up_timeout

    async def set_maintenance(self, m: Maintenance) -> None:
        value = json.dumps(m.to_json(), sort_keys=True)
        sql = ("INSERT INTO settings (key, value_json, updated_at) "
               "VALUES (:'k', CAST(:'v' AS jsonb), now()) ON CONFLICT (key) DO UPDATE "
               "SET value_json = EXCLUDED.value_json, updated_at = now();\n")
        await self.c("exec", "-T", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-q",
                     "-U", "selfmcp", "-d", "selfmcp", "-v", f"k={MAINTENANCE_SETTING_KEY}",
                     "-v", f"v={value}", stdin=sql.encode(), limit_s=60)

    async def stop_for_update(self) -> None:
        """The worker; connector runners are stopped through the orchestrator
        (``ComposeAppOps.stop_runners``) so none is restarted behind its back."""
        services = await self.c.services()
        if "worker" in services:
            await self.c("stop", "worker", limit_s=120)

    async def pull(self, images: Mapping[str, str]) -> None:
        for ref in sorted(set(images.values())):
            await self.c.docker_cmd("pull", "--quiet", ref, limit_s=1800)

    async def up(self, images: Mapping[str, str], *, recreate_vaultd: bool,
                 unpin: Collection[str] = ()) -> None:
        self.c.pin(pins_for({k: v for k, v in images.items() if k != SELF_COMPONENT}),
                   remove=[COMPONENT_ENV[k] for k in unpin
                           if k in COMPONENT_ENV and k != SELF_COMPONENT])
        services = [s for s in await self.c.services() if s != self.self_service]
        try:
            if recreate_vaultd and "vaultd" in services:
                await self.c("up", "-d", "--no-build", "--force-recreate", "vaultd",
                             limit_s=self.up_timeout)
            await self.c("up", "-d", "--no-build", *services, limit_s=self.up_timeout)
        except CommandFailed as exc:
            bad = await self.failed_containers(services)
            if bad:  # the release's own containers exited or are unhealthy
                raise StepFailed(f"{exc}; failing: {', '.join(bad)}",
                                 release_fault=True) from exc
            raise  # compose or the daemon (disk full, port clash): not the release

    async def failed_containers(self, services: Sequence[str]) -> list[str]:
        try:
            res = await self.c("ps", "-a", "--format", "json", *services, limit_s=60)
        except CommandFailed:
            return []
        bad: set[str] = set()
        for row in _json_rows(res.out):
            state, health = str(row.get("State", "")), str(row.get("Health", ""))
            code = row.get("ExitCode") or 0
            if state in ("restarting", "dead") or health == "unhealthy" or \
                    (state == "exited" and code != 0):
                bad.add(str(row.get("Service")))
        return sorted(bad)

    async def running_images(self) -> Mapping[str, str]:
        res = await self.c("ps", "--format", "json", limit_s=60)
        return {str(r.get("Service")): str(r.get("Image")) for r in _json_rows(res.out)}

    def pin_self(self, ref: str) -> None:
        """Owner-run self-update: pin the new updater; ``docker compose up -d updater`` on
        the host applies it (a container cannot replace itself mid-command)."""
        self.c.pin({COMPONENT_ENV[SELF_COMPONENT]: ref})


def _json_rows(out: bytes) -> list[dict[str, Any]]:
    """``docker compose ps --format json``: one object per line (v2.21+) or one array."""
    text = out.decode("utf-8", "replace").strip()
    rows: list[Any] = []
    if text.startswith("["):
        try:
            rows = list(json.loads(text))
        except ValueError:
            rows = []
    else:
        for line in text.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return [r for r in rows if isinstance(r, dict)]


PG_DUMP_MAGIC = b"PGDMP"


class ComposeSnapshots:
    """Pre-update dumps: plaintext copies of the database on the updater volume (0700
    folder, 0600 files), kept outside the restic backups and never pruned yet (ADR
    0081 #6)."""

    def __init__(self, compose: Compose, folder: Path | str) -> None:
        self.c = compose
        self.folder = Path(folder)

    async def dump(self, label: str) -> str:
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        sid = f"{label}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
        path = self.folder / f"{sid}.dump"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            try:
                await self.c.stream("exec", "-T", "postgres", "pg_dump", "-U", "selfmcp",
                                    "-d", "selfmcp", "-Fc", stdout_fd=fd, limit_s=1800)
                os.fsync(fd)
            finally:
                os.close(fd)
            with path.open("rb") as f:
                if f.read(len(PG_DUMP_MAGIC)) != PG_DUMP_MAGIC:
                    raise RuntimeError("pg_dump wrote no custom-format archive")
            # the archive must read back to its end (table of contents and data offsets)
            await self.c.stream("exec", "-T", "postgres", "pg_restore", "--list",
                                stdin_path=path, limit_s=600)
        except Exception:
            # never deleted (data rule): kept aside so it is not mistaken for a snapshot
            os.replace(path, path.with_name(path.name + ".failed"))
            raise
        return sid

    async def restore(self, snapshot_id: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", snapshot_id):
            raise ValueError("bad snapshot id")
        path = self.folder / f"{snapshot_id}.dump"
        if not path.is_file():
            raise FileNotFoundError(f"snapshot {snapshot_id} is missing")
        # nothing may hold the database open while it is replaced; the rollback's `up`
        # starts everything again
        users = [s for s in await self.c.services() if s not in ("postgres", "updater")]
        if users:
            await self.c("stop", *users, limit_s=300)
        await self.c.stream("exec", "-T", "postgres", "pg_restore", "-U", "selfmcp", "-d",
                            "selfmcp", "--clean", "--if-exists", "--single-transaction",
                            stdin_path=path, limit_s=1800)


class ComposeMigrator:
    def __init__(self, compose: Compose) -> None:
        self.c = compose

    async def expand_only_violations(self, image: str, from_head: str) -> Sequence[str]:
        res = await self.c.docker_cmd(
            "run", "--rm", "--network", "none", "--entrypoint", "selfmcp", image,
            "db", "expand-check", "--from", from_head, limit_s=300, check=False)
        if res.code == 0:
            return []
        lines = [ln for ln in res.err.splitlines()
                 if ln.strip() and not ln.startswith("warning:")]
        if res.code == 1 and lines:
            return lines
        raise CommandFailed(["docker", "run", "expand-check"], res.code, res.err)

    async def upgrade(self, image: str, head: str) -> None:
        """The image migrates to its own head; the driver compares it with ``head``."""
        await self.c("run", "--rm", "--no-deps", "-T", "migrate", limit_s=1800,
                     env={"SELFMCP_APP_IMAGE": image})

    async def current_head(self) -> str | None:
        res = await self.c("exec", "-T", "postgres", "psql", "-U", "selfmcp", "-d",
                           "selfmcp", "-tAc", "SELECT version_num FROM alembic_version",
                           limit_s=60, check=False)
        heads = res.out.decode("utf-8", "replace").split()
        return heads[0] if res.code == 0 and len(heads) == 1 else None


def _json_out(res: Result) -> Any:
    text = res.out.decode("utf-8", "replace")
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
    if start < 0:
        raise RuntimeError("no JSON in the command output")
    return json.loads(text[start:])


class ComposeAppOps:
    def __init__(self, compose: Compose, *, health_budget: timedelta = HEALTH_TIMEOUT,
                 retry_every: float = 3.0) -> None:
        self.c = compose
        self.health_budget = health_budget
        self.retry_every = retry_every

    async def _ops(self, *args: str, stdin: dict[str, Any] | None = None,
                   limit_s: float = 120) -> Any:
        res = await self.c("exec", "-T", "app", "selfmcp", "ops", *args,
                           stdin=json.dumps(stdin or {}).encode(), limit_s=limit_s)
        return _json_out(res)

    async def prepare_health(self) -> HealthProbe:
        d = await self._ops("health-prepare")
        return HealthProbe(static_token=d.get("static_token"), oauth=d.get("oauth"),
                           connections=list(d.get("connections") or []),
                           services=list(d.get("services") or []),
                           vault=d.get("vault") if isinstance(d.get("vault"), dict)
                           else None)

    async def stop_runners(self) -> Sequence[str]:
        if "orchestrator" not in await self.c.services():
            return []
        return list((await self._ops("runners", "stop", limit_s=300)).get("stopped") or [])

    async def resume_services(self) -> Sequence[str]:
        if "orchestrator" not in await self.c.services():
            return []
        res = await self.c("exec", "-T", "app", "selfmcp", "ops", "runners", "resume",
                           stdin=b"{}", limit_s=300, check=False)
        if res.code != 0:  # the health gate reports which ones are not running
            return []
        return list(_json_out(res).get("started") or [])

    def health_gate(self, probe: HealthProbe) -> ExecHealthGate:
        return ExecHealthGate(self, probe, retry_every=self.retry_every)

    async def cleanup_health(self, probe: HealthProbe) -> None:
        if probe.connections:
            await self._ops("health-cleanup", stdin={"connections": probe.connections})

    async def record(self, row: UpdateHistoryRow) -> None:
        await self._ops("record-update", stdin={
            "id": row.id, "from_version": row.from_version, "to_version": row.to_version,
            "to_seq": row.to_seq, "outcome": row.outcome, "failed_phase": row.failed_phase,
            "started_at": row.started_at.isoformat(),
            "finished_at": row.finished_at.isoformat(), "error": row.error,
            "steps": [list(s) for s in row.steps]})


class ExecHealthGate:
    """``selfmcp ops health`` in the (new) app container, retried until every check
    passes or the budget runs out (the app may still be starting)."""

    def __init__(self, ops: ComposeAppOps, probe: HealthProbe, *,
                 retry_every: float = 3.0) -> None:
        self.ops = ops
        self.probe = probe
        self.retry_every = retry_every

    async def run(self, budget: timedelta = HEALTH_TIMEOUT) -> HealthReport:
        started = time.monotonic()
        limit = min(budget, self.ops.health_budget).total_seconds()
        last: list[HealthResult] = [HealthResult(n, False, "not run") for n in HEALTH_CHECKS]
        while True:
            left = limit - (time.monotonic() - started)
            if left <= 0:
                break
            res = await self.ops.c("exec", "-T", "app", "selfmcp", "ops", "health",
                                   stdin=json.dumps(self.probe.to_stdin()).encode(),
                                   limit_s=max(5.0, left), check=False)
            try:
                d = _json_out(res)
            except (RuntimeError, ValueError):
                d = None
            if isinstance(d, dict) and isinstance(d.get("results"), list):
                last = [HealthResult(r["name"], bool(r.get("ok")), str(r.get("detail", ""))[:200])
                        for r in d["results"] if r.get("name") in HEALTH_CHECKS]
                if d.get("refresh_token") and self.probe.oauth:
                    self.probe.oauth = {**self.probe.oauth,
                                        "refresh_token": str(d["refresh_token"])}
                if all(r.ok for r in last) and {r.name for r in last} >= set(HEALTH_CHECKS):
                    break
            else:
                last = [HealthResult("healthz", False, "app container not answering")]
            await asyncio.sleep(min(self.retry_every, max(0.0, limit - (time.monotonic() -
                                                                        started))))
        return HealthReport(results=tuple(last), elapsed_s=time.monotonic() - started)
