"""``selfmcp-install restore`` (ARCH §14.2; ADR 0074 #4, ADR 0078).

A fresh server is provisioned like a new install (same steps, its own hostname and
secrets), then the backup is brought back in ``RESTORE_ORDER``, every step over the
installer's SSH key as the admin user:

    fetch       backup runner: restic restore of the snapshot into the data volume's
                staging folder (network: edge, the backup target only)
    verify      the snapshot holds the dump and the wrapped keys; its migration head is
                known to this release
    stop        everything but Postgres stopped
    files       runner moves the restored sources into place (no network); whatever the
                new stack had made moves to .pre-restore-<time>/, nothing is deleted
    database    runner pg_restore as the database owner into a new database, then the
                names swap (the fresh one is kept aside; network: core only)
    migrate     the migrate one-shot (app role grants) + vaultd's own role (db-role)
    vault_unlock, server_key
                vaultd and the app start (the proxy stays stopped, so nobody can approve
                anything); ``selfmcp backup close-drafts`` closes every draft the snapshot
                left pending or sending (it may have gone out after the snapshot: the
                send ledger only knows earlier sends); ``selfmcp backup restore-keys`` unlocks the
                restored vault with the password or the recovery phrase and installs the
                keys from secrets/server.key.wrapped (vaultd's key and the app's)
    hostname    the new server keeps its own hostname; AI clients sign in again if it
                differs from the old one (reported)
    connectors  connector volumes created with the orchestrator's labels and filled from
                the snapshot; every local connector built again from its restored source
                (the artifact must equal its pin)
    up, health  the whole stack restarted (the app loads the restored keys), /healthz and
                vaultd's service class answer; the staging copy left on the data volume
                (``backup/staging/restore``) is reported for the owner to remove

Secrets (target credentials, restic password, vault password or phrase) go to the server
only on stdin of the command that needs them.
"""

from __future__ import annotations

import json
import shlex
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from pydantic import SecretStr

from selfmcp_core.contracts.backups import RESTORE_ORDER, RestoreStep, check_restore_order

PROJECT = "selfmcp"  # deploy/compose.yaml `name:`
ORCH_PREFIX = "selfmcp"  # the orchestrator's default volume prefix
UPLOAD_DIR = "/var/tmp/selfmcp-upload"  # noqa: S108 - path on the server (as provisioning)
STOP_SERVICES = ("caddy", "app", "worker", "orchestrator", "vaultd")

Log = Callable[[str], None]


class RestoreFailed(RuntimeError):
    def __init__(self, step: str, message: str) -> None:
        super().__init__(f"{step}: {message}")
        self.step = step


class RemoteLike(Protocol):  # the part of ``SSHSession`` used here
    async def run(self, command: str, *, check: bool = True, sudo: bool | None = None,
                  input: bytes | None = None, time_limit: float | None = 900) -> Any: ...
    async def upload(self, local: Path, remote: str) -> None: ...
    async def write_file(self, path: str, data: bytes, *, mode: str = "0644",
                         owner: str = "root:root") -> bool: ...


@dataclass
class RestoreRequest:
    plan: Mapping[str, Any] = field(repr=False)  # v, target, secrets, restic_password
    unlock: Mapping[str, str] = field(repr=False)  # {"password"} or {"recovery_phrase"}
    backup_image: str = "selfmcp-backup:dev"
    backup_archive: Path | None = None  # `docker save` of the image (until releases)
    snapshot: str = "latest"
    cacert: Path | None = None  # a CA for an S3 endpoint with a private CA

    def check(self) -> None:
        if len([k for k in ("password", "recovery_phrase") if self.unlock.get(k)]) != 1:
            raise ValueError("give the vault password or the recovery phrase (one of them)")
        for k in ("target", "restic_password"):
            if not self.plan.get(k):
                raise ValueError(f"the backup plan lacks {k}")


@dataclass
class RestoreReport:
    done: list[RestoreStep] = field(default_factory=list)
    snapshot: str | None = None
    version: str | None = None
    head: str | None = None
    placed: list[str] = field(default_factory=list)
    volumes: list[str] = field(default_factory=list)
    connectors: list[dict[str, Any]] = field(default_factory=list)
    keys: dict[str, Any] = field(default_factory=dict)
    drafts_closed: list[str] = field(default_factory=list)
    hostname: str | None = None
    notes: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def to_json(self) -> dict[str, Any]:
        return {"done": list(self.done), "snapshot": self.snapshot, "version": self.version,
                "head": self.head, "placed": self.placed, "volumes": self.volumes,
                "connectors": self.connectors, "keys": self.keys,
                "drafts_closed": self.drafts_closed,
                "hostname": self.hostname, "notes": self.notes, "seconds": self.seconds}


def _json_tail(out: str, step: str) -> dict[str, Any]:
    for line in reversed(out.strip().splitlines()):
        line = line.strip()
        if line.startswith(("{", "[")):
            try:
                v = json.loads(line)
            except ValueError:
                continue
            return v if isinstance(v, dict) else {"items": v}
    raise RestoreFailed(step, "no result from the server: " + out.strip()[-300:])


class HostRestore:
    def __init__(self, remote: RemoteLike, req: RestoreRequest, *,
                 deploy_dir: str = "/opt/selfmcp", log: Log = lambda _m: None,
                 sleep: Callable[[float], Awaitable[None]] | None = None) -> None:
        import asyncio

        self.r, self.req, self.log = remote, req, log
        self.deploy_dir = deploy_dir
        self.d = shlex.quote(deploy_dir)
        self.report = RestoreReport()
        self.sleep = sleep or asyncio.sleep

    # ------------------------------------------------------------------ helpers
    async def sh(self, step: str, command: str, *, input: bytes | None = None,
                 check: bool = True, time_limit: float = 1800) -> str:
        res = await self.r.run(command, check=False, input=input, time_limit=time_limit)
        if check and not res.ok:
            raise RestoreFailed(step, (res.stderr or res.stdout or "").strip()[-600:])
        return str(res.stdout)

    def compose(self, args: str) -> str:
        return f"cd {self.d} && docker compose {args}"

    def runner(self, args: str, *, network: str, mounts: Sequence[str] = (),
               pg: bool = False) -> str:
        """One-shot backup runner on the stack's data volume."""
        parts = ["docker run --rm -i", f"--network {shlex.quote(network)}",
                 f"-v {PROJECT}_data:/data"]
        if self.req.cacert is not None:
            parts += [f"-v {self.d}/backup-ca.pem:/ca.pem:ro",
                      "-e SELFMCP_BACKUP_CACERT=/ca.pem"]
        parts += [f"-v {shlex.quote(m)}" for m in mounts]
        prefix = ""
        if pg:  # the owner URL from the stack's .env, passed by name (not in argv)
            prefix = (f"cd {self.d} && set -a && . ./.env && set +a && SELFMCP_BACKUP_PG_URL="
                      "\"postgresql://selfmcp:${POSTGRES_PASSWORD}@postgres:5432/selfmcp\" ")
            parts.append("-e SELFMCP_BACKUP_PG_URL")
        parts += [shlex.quote(self.req.backup_image), args]
        return prefix + " ".join(parts)

    def _step(self, name: RestoreStep) -> None:
        check_restore_order([*self.report.done, name])
        self.log(f"RUNNING: restore {name} ({len(self.report.done) + 1}/"
                 f"{len(RESTORE_ORDER)})")

    def _done(self, name: RestoreStep) -> None:
        self.report.done.append(name)

    async def wait_healthy(self, step: str, service: str, budget: float = 240) -> None:
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            out = await self.sh(step, self.compose(
                f"ps --format '{{{{.Service}}}} {{{{.Health}}}}' {service} 2>/dev/null"),
                check=False)
            if f"{service} healthy" in out:
                return
            await self.sleep(3)
        raise RestoreFailed(step, f"{service} did not become healthy")

    # ------------------------------------------------------------------ steps
    async def prepare(self) -> None:
        """The runner image and the optional CA on the server."""
        img = shlex.quote(self.req.backup_image)
        present = (await self.r.run(f"docker image inspect {img} >/dev/null 2>&1",
                                    check=False)).ok
        if not present and self.req.backup_archive is not None:
            await self.r.run(f"install -d -m 0700 -o {self.r_user()} {UPLOAD_DIR}")
            target = f"{UPLOAD_DIR}/backup.tar"
            await self.r.upload(self.req.backup_archive, target)
            try:
                await self.sh("fetch", f"docker load -q -i {target}")
            finally:
                await self.r.run(f"rm -f {target}", check=False)
        elif not present:
            await self.sh("fetch", f"docker pull -q {img}")
        if self.req.cacert is not None:
            await self.r.write_file(f"{self.deploy_dir}/backup-ca.pem",
                                    self.req.cacert.read_bytes(), mode="0644")

    def r_user(self) -> str:
        return str(getattr(self.r, "user", "root"))

    async def fetch_verify(self) -> list[dict[str, Any]]:
        self._step("fetch")
        plan = {**self.req.plan, "volumes": []}
        out = await self.sh("fetch", self.runner(
            f"restore-fetch --snapshot {shlex.quote(self.req.snapshot)}",
            network=f"{PROJECT}_edge"), input=json.dumps(plan).encode(), check=False)
        res = _json_tail(out, "fetch")
        if "error" in res:
            raise RestoreFailed("fetch", str(res["error"]))
        self._done("fetch")
        self._step("verify")
        self.report.snapshot, self.report.version = res.get("snapshot"), res.get("version")
        self.report.head = res.get("head")
        self._done("verify")  # the runner verified (dump, wrapped keys, known head)
        return list(res.get("volumes") or [])

    async def stop(self) -> None:
        self._step("stop")
        await self.sh("stop", self.compose("stop " + " ".join(STOP_SERVICES) + " 2>&1"))
        # connector runners are the orchestrator's containers, not compose services
        await self.sh("stop", "ids=$(docker ps -q --filter label=selfmcp.role=runner); "
                              "[ -z \"$ids\" ] || docker stop $ids >/dev/null", check=False)
        self._done("stop")

    async def files(self) -> None:
        self._step("files")
        res = _json_tail(await self.sh("files", self.runner("restore-files", network="none"),
                                       check=False), "files")
        if "error" in res:
            raise RestoreFailed("files", str(res["error"]))
        self.report.placed = list(res.get("placed") or [])
        self._done("files")

    async def database(self) -> None:
        self._step("database")
        res = _json_tail(await self.sh("database", self.runner(
            "restore-db", network=f"{PROJECT}_core", pg=True), check=False), "database")
        if "error" in res:
            raise RestoreFailed("database", str(res["error"]))
        if res.get("previous_kept_as"):
            self.report.notes.append(f"the fresh server's own database is kept as "
                                     f"{res['previous_kept_as']} (remove it when done)")
        self._done("database")

    async def migrate(self) -> None:
        self._step("migrate")
        await self.sh("migrate", self.compose("run --rm --no-deps -T migrate 2>&1"))
        # the dump was loaded without owners: vaultd's own role takes its tables back
        await self.sh("migrate", f"cd {self.d} && set -a && . ./.env && set +a && "
                      "if [ -n \"${SELFMCP_VAULTD_DATABASE_URL:-}\" ]; then "
                      "SELFMCP_VAULTD_ADMIN_DATABASE_URL=\"postgresql://selfmcp:"
                      "${POSTGRES_PASSWORD}@postgres:5432/selfmcp\" docker compose run --rm "
                      "--no-deps -T -e SELFMCP_VAULTD_ADMIN_DATABASE_URL vaultd db-role; fi")
        self._done("migrate")

    async def vault_and_keys(self) -> None:
        self._step("vault_unlock")
        await self.sh("vault_unlock", self.compose("up -d --no-deps vaultd 2>&1"))
        await self.wait_healthy_or_running("vault_unlock", "vaultd")
        await self.sh("vault_unlock", self.compose("up -d --no-deps app 2>&1"))
        await self.wait_healthy("vault_unlock", "app")
        closed = _json_tail(await self.sh("vault_unlock", self.compose(
            "exec -T app selfmcp backup close-drafts 2>&1"), check=False), "vault_unlock")
        if "closed" not in closed:
            raise RestoreFailed("vault_unlock", "could not close the restored drafts")
        self.report.drafts_closed = [str(d) for d in closed["closed"]]
        if self.report.drafts_closed:
            self.report.notes.append(
                f"{len(self.report.drafts_closed)} draft(s) waiting at backup time were "
                "closed (they may have been sent after the backup); see the panel Inbox")
        out = await self.sh("vault_unlock", self.compose(
            "exec -T app selfmcp backup restore-keys 2>&1"),
            input=json.dumps(dict(self.req.unlock)).encode(), check=False)
        res = _json_tail(out, "vault_unlock")
        if res.get("vault") != "unlocked":
            raise RestoreFailed("vault_unlock", "the vault did not open with what was given")
        self._done("vault_unlock")
        self._step("server_key")
        if not res.get("service_ready"):
            raise RestoreFailed("server_key", "vaultd could not open the service class "
                                "with the restored server key")
        self.report.keys = {k: res.get(k) for k in ("unlocked_with", "written", "unchanged")}
        self._done("server_key")

    async def wait_healthy_or_running(self, step: str, service: str,
                                      budget: float = 120) -> None:
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            out = await self.sh(step, self.compose(
                f"ps --format '{{{{.Service}}}} {{{{.State}}}} {{{{.Health}}}}' {service}"),
                check=False)
            if f"{service} running" in out and "starting" not in out:
                return
            await self.sleep(2)
        raise RestoreFailed(step, f"{service} is not running")

    async def hostname(self) -> None:
        self._step("hostname")
        env = await self.sh("hostname", f"cd {self.d} && grep -E '^SELFMCP_PUBLIC_URL=' .env",
                            check=False)
        self.report.hostname = env.strip().partition("=")[2] or None
        self.report.notes.append(
            "AI clients reconnect to the restored server; if its address differs from the "
            "old one, each client signs in again")
        self._done("hostname")

    async def connectors(self, vols: Sequence[Mapping[str, Any]]) -> None:
        self._step("connectors")
        mounts = []
        for v in vols:
            name = shlex.quote(str(v["volume"]))
            labels = {"selfmcp.role": "volume", "selfmcp.prefix": ORCH_PREFIX,
                      "selfmcp.instance": str(v["instance"]),
                      "selfmcp.volume": str(v["name"]),
                      "selfmcp.size_mb": str(v.get("size_mb", 100))}
            flags = " ".join(f"--label {shlex.quote(f'{k}={x}')}" for k, x in labels.items())
            await self.sh("connectors", f"docker volume inspect {name} >/dev/null 2>&1 || "
                                        f"docker volume create {flags} {name} >/dev/null")
            mounts.append(f"{v['volume']}:/vols/{v['instance']}/{v['name']}")
        if vols:
            res = _json_tail(await self.sh("connectors", self.runner(
                "restore-volumes --mounts /vols", network="none", mounts=mounts),
                check=False), "connectors")
            if "error" in res:
                raise RestoreFailed("connectors", str(res["error"]))
            self.report.volumes = list(res.get("volumes") or [])
        has_orch = "orchestrator" in await self.sh(
            "connectors", self.compose("config --services"), check=False)
        if has_orch:
            await self.sh("connectors", self.compose("up -d --no-deps orchestrator 2>&1"))
            await self.wait_healthy("connectors", "orchestrator")
            out = await self.sh("connectors", self.compose(
                "exec -T app selfmcp backup reinstall-connectors 2>&1"), time_limit=2400,
                check=False)
            self.report.connectors = list(_json_tail(out, "connectors").get("items") or [])
            bad = [c["instance"] for c in self.report.connectors if c.get("state") == "error"]
            if bad:
                self.report.notes.append("connectors held for the owner (artifact differs "
                                         "from its pin or the build failed): "
                                         + ", ".join(bad))
        self._done("connectors")

    async def up_health(self) -> None:
        self._step("up")
        await self.sh("up", self.compose("up -d 2>&1"), time_limit=1800)
        # the app and the worker started before the keys were installed: reload them
        await self.sh("up", self.compose("restart app worker 2>&1"))
        self._done("up")
        self._step("health")
        await self.wait_healthy("health", "app")
        st = await self.sh("health", self.compose(
            "exec -T vaultd selfmcp-vaultd healthcheck && echo service-ready"), check=False)
        if "service-ready" not in st:
            raise RestoreFailed("health", "vaultd's service class is not ready")
        self._done("health")
        self.report.notes.append(
            "a second copy of the restored data stays in the data volume under "
            "backup/staging/restore (and the previous contents under .pre-restore-*); "
            "remove them once the restored server looks right")

    async def run(self) -> RestoreReport:
        self.req.check()
        t0 = time.monotonic()
        await self.prepare()
        vols = await self.fetch_verify()
        await self.stop()
        await self.files()
        await self.database()
        await self.migrate()
        await self.vault_and_keys()
        await self.hostname()
        await self.connectors(vols)
        await self.up_health()
        self.report.seconds = round(time.monotonic() - t0, 1)
        return self.report


def plan_from_answers(repository: str, settings: Mapping[str, str],
                      secrets: Mapping[str, str], restic_password: SecretStr | str
                      ) -> dict[str, Any]:
    """The runner's plan from ``--from <restic repository>`` and the owner's answers."""
    from selfmcp_installer.restore.target import parse_repository

    kind, parsed = parse_repository(repository)
    pw = restic_password.get_secret_value() if isinstance(restic_password, SecretStr) \
        else restic_password
    return {"v": 1, "target": {"kind": kind, "settings": {**parsed, **settings}},
            "secrets": dict(secrets), "restic_password": pw}
