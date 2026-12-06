"""What the provisioner does on the host (ADR 0104). It is the only part of the control
plane that holds the Docker socket; the web side asks it through ``service`` with a token.

Every action names one tenant folder and one compose project the control plane recorded;
nothing here takes a path, an image or a command from the request beyond those.
Deleting never removes data outright: volumes are archived into ``<root>/trash`` first and
only an explicit ``purge`` of that trash entry removes the archive.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from selfmcp_cloud.provisioner import files as F
from selfmcp_cloud.provisioner.shell import CommandError, Result, Runner
from selfmcp_cloud.provisioner.shell import run as real_run

log = logging.getLogger("selfmcp.cloud.provisioner")
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
TRASH_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")


class OpError(RuntimeError):
    """Plain words for the console and the sign-up page."""


@dataclass
class Step:
    id: str
    label: str
    state: str = "pending"     # pending | running | done | failed | skipped
    detail: str = ""


@dataclass
class Job:
    tenant: str
    kind: str
    steps: list[Step]
    state: str = "running"     # running | done | failed
    error: str = ""
    result: dict[str, Any] = field(default_factory=dict)
    started: float = field(default_factory=time.time)
    finished: float = 0.0

    def step(self, sid: str) -> Step:
        return next(s for s in self.steps if s.id == sid)

    def as_dict(self) -> dict[str, Any]:
        return {"tenant": self.tenant, "kind": self.kind, "state": self.state,
                "error": self.error, "result": self.result, "started": self.started,
                "finished": self.finished,
                "steps": [s.__dict__ for s in self.steps]}


@dataclass(frozen=True)
class Target:
    """One tenant stack as the control plane recorded it."""

    name: str
    project: str
    dir: str

    def check(self, root: str, adopted: bool) -> None:
        if not PROJECT_RE.match(self.project):
            raise OpError("bad project name")
        d = os.path.normpath(self.dir)
        if d != self.dir or not d.startswith("/"):
            raise OpError("bad tenant folder")
        if not adopted and not d.startswith(f"{root}/tenants/"):
            raise OpError("a tenant folder lives under <root>/tenants")

    def container(self, service: str) -> str:
        return f"{self.project}-{service}-1"


CREATE_STEPS = (("files", "Prepare the server folder"),
                ("start", "Start the database, the vault and the app"),
                ("health", "Wait for the app to answer"),
                ("vault", "Give the vault tables to the vault service alone"),
                ("tls", "Get the HTTPS certificate"),
                ("setup", "Create your one-time owner setup link"))


class Ops:
    def __init__(self, *, root: str, bundle_dir: Path, welcome_dir: Path,
                 helper_image: str, run: Runner = real_run,
                 fw_dir: str = "/run/selfmcp-fw", front_container: str = "selfmcp-cloud-front-1",
                 tls_verify: bool = True, health_limit_s: float = 300.0,
                 clock: Callable[[], float] = time.time,
                 probe_ip: str = "",
                 https_probe: Callable[[str, str, bool], Any] | None = None) -> None:
        self.root = root.rstrip("/")
        self.bundle_dir = bundle_dir
        self.welcome_dir = welcome_dir
        self.helper_image = helper_image
        self.run = run
        self.fw_dir = fw_dir
        self.front_container = front_container
        self.tls_verify = tls_verify
        self.health_limit_s = health_limit_s
        self.clock = clock
        self.probe_ip = probe_ip
        self.https_probe = https_probe or _https_get
        self.jobs: dict[str, Job] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.create_lock = asyncio.Lock()   # one new stack at a time (memory spikes)
        self.front_lock = asyncio.Lock()
        self._stats_cache: tuple[float, dict[str, Any]] | None = None
        self._disk_cache: tuple[float, dict[str, int]] | None = None

    # ------------------------------------------------------------------ helpers
    def lock(self, name: str) -> asyncio.Lock:
        return self.locks.setdefault(name, asyncio.Lock())

    async def sh(self, argv: Sequence[str], *, check: bool = True, wait_s: float = 600,
                 env: dict[str, str] | None = None, stdin: bytes | None = None) -> Result:
        res = await self.run(list(argv), wait_s=wait_s, env=env, stdin=stdin)
        if check and not res.ok:
            raise CommandError(argv, res)
        return res

    def compose(self, t: Target, *args: str) -> list[str]:
        # COMPOSE_FILE in the stack's .env is resolved against the working directory, so
        # compose runs from the stack folder (env -C), not only with --project-directory
        return ["env", "-C", t.dir, "docker", "compose", "--project-directory", t.dir,
                "-p", t.project, *args]

    def release_images(self) -> dict[str, str]:
        p = Path(self.root) / "release.env"
        try:
            return F.release_images(p.read_text())
        except FileNotFoundError:
            raise OpError(f"{p} is missing: the host has no release to run") from None

    async def ensure_images(self, images: dict[str, str]) -> None:
        for ref in sorted(set(images.values())):
            if (await self.sh(["docker", "image", "inspect", ref], check=False,
                              wait_s=60)).ok:
                continue
            res = await self.sh(["docker", "pull", ref], check=False, wait_s=1200)
            if not res.ok:
                raise OpError(f"image {ref} is not on this host and cannot be pulled")

    # ------------------------------------------------------------------ files
    def write_files(self, t: Target, spec: F.TenantSpec, images: dict[str, str], *,
                    vault_role: bool | None = None) -> None:
        d = Path(t.dir)
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o750)  # noqa: S103 - compose reads it as root; others nothing
        for name in F.BUNDLE_FILES:
            src = self.bundle_dir / name
            if src.is_file():
                shutil.copyfile(src, d / name)
        env = F.parse_env(_read(d / ".env"))
        app_env = F.parse_env(_read(d / "app.env"))
        for name, text in F.render_all(spec, images, env, app_env,
                                       vault_role=vault_role).items():
            _write(d / name, text, 0o600 if name.endswith("env") else 0o644)
        fw = Path(F.fw_subdir(spec))
        fw.mkdir(parents=True, exist_ok=True)
        os.chmod(fw, 0o755)  # noqa: S103 - the host's firewall unit reads it

    def tenant_env(self, t: Target) -> dict[str, str]:
        return F.parse_env(_read(Path(t.dir) / ".env"))

    # ------------------------------------------------------------------ create
    def start_create(self, t: Target, spec: F.TenantSpec, host: str) -> Job:
        t.check(self.root, adopted=False)
        cur = self.jobs.get(t.name)
        if cur is not None and cur.state == "running":
            return cur
        job = Job(t.name, "create", [Step(i, lbl) for i, lbl in CREATE_STEPS])
        self.jobs[t.name] = job
        task = asyncio.get_running_loop().create_task(self._create(job, t, spec, host))
        task.add_done_callback(lambda _t: None)
        return job

    async def _create(self, job: Job, t: Target, spec: F.TenantSpec, host: str) -> None:
        step: Step | None = None
        try:
            async with self.create_lock, self.lock(t.name):
                step = self._begin(job, "files")
                images = self.release_images()
                await self.ensure_images(images)
                self.write_files(t, spec, images)
                self._done(step)

                step = self._begin(job, "start")
                await self.sh(self.compose(t, "up", "-d", "--remove-orphans"), wait_s=900)
                self._done(step)

                step = self._begin(job, "health")
                await self.wait_healthy(t)
                self._done(step)

                step = self._begin(job, "vault")
                step.detail = await self.vault_role(t, spec, images)
                self._done(step)

            step = self._begin(job, "tls")
            step.detail = await self.warm_tls(host)
            self._done(step)

            step = self._begin(job, "setup")
            job.result["setup_token"] = await self.setup_token(t)
            job.result["version"] = await self.app_version(t)
            self._done(step)
            job.state = "done"
        except Exception as exc:  # the page shows what happened; the web side retries
            msg = str(exc) if isinstance(exc, OpError | CommandError) else \
                f"{type(exc).__name__}: {exc}"
            log.warning("create %s failed: %s", t.name, msg)
            if step is not None:
                step.state, step.detail = "failed", msg[:400]
            job.state, job.error = "failed", msg[:400]
        finally:
            job.finished = self.clock()

    def _begin(self, job: Job, sid: str) -> Step:
        s = job.step(sid)
        s.state = "running"
        return s

    @staticmethod
    def _done(s: Step) -> None:
        s.state = "done"

    async def wait_healthy(self, t: Target, limit_s: float | None = None) -> None:
        deadline = self.clock() + (limit_s or self.health_limit_s)
        last = ""
        while self.clock() < deadline:
            res = await self.sh(["docker", "inspect", "-f", "{{.State.Health.Status}}",
                                 t.container("app")], check=False, wait_s=30)
            last = res.out.strip() or res.tail()
            if res.ok and last == "healthy":
                return
            await asyncio.sleep(2)
        logs = await self.sh(["docker", "logs", "--tail", "15", t.container("app")],
                             check=False, wait_s=30)
        raise OpError(f"the app did not become healthy ({last or 'no status'}); last log "
                      f"lines: {logs.tail(300)}")

    async def vault_role(self, t: Target, spec: F.TenantSpec, images: dict[str, str]) -> str:
        """vaultd's own role owns the vault tables (as the installer's vault_db_role step)."""
        owner = (await self.sh(self.compose(
            t, "exec", "-T", "postgres", "psql", "-U", "selfmcp", "-d", "selfmcp", "-tAc",
            "SELECT tableowner FROM pg_tables WHERE tablename = 'vault_meta'"),
            check=False, wait_s=60)).out.strip()
        env = self.tenant_env(t)
        if owner == F.VAULT_ROLE and "SELFMCP_VAULTD_DATABASE_URL" in env:
            return "already done"
        if not owner:
            raise OpError("the vault tables do not exist: the app's migration did not run")
        self.write_files(t, spec, images, vault_role=True)
        env = self.tenant_env(t)
        admin = f"postgresql://selfmcp:{env['POSTGRES_PASSWORD']}@postgres:5432/selfmcp"
        await self.sh(self.compose(t, "run", "--rm", "--no-deps", "-T", "-e",
                                   "SELFMCP_VAULTD_ADMIN_DATABASE_URL", "vaultd", "db-role"),
                      env={"SELFMCP_VAULTD_ADMIN_DATABASE_URL": admin}, wait_s=300)
        await self.sh(self.compose(t, "up", "-d", "vaultd"), wait_s=600)
        return f"vault tables owned by {F.VAULT_ROLE}"

    async def warm_tls(self, host: str) -> str:
        """Ask the front for the tenant's name once, so the certificate exists before the
        tester opens the link (on-demand TLS issues it on the first request)."""
        last = ""
        for _ in range(30):
            try:
                code = await self.https_probe(host, self.probe_ip, self.tls_verify)
                if code == 200:
                    return "certificate ready"
                last = f"HTTP {code}"
            except Exception as exc:
                last = f"{type(exc).__name__}: {exc}"[:200]
            await asyncio.sleep(3)
        raise OpError(f"https://{host} does not answer yet ({last}); the name must point at "
                      "this server and ports 80 and 443 must be open")

    async def setup_token(self, t: Target) -> str:
        res = await self.sh(self.compose(t, "exec", "-T", "app", "selfmcp", "admin",
                                         "setup-token"), wait_s=120)
        token = res.out.strip().splitlines()[-1].strip() if res.out.strip() else ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,200}", token):
            raise OpError("the app did not hand out a setup token")
        return token

    async def app_version(self, t: Target) -> str:
        res = await self.sh(["docker", "exec", t.container("app"), "python", "-c",
                             "import selfmcp_core; print(selfmcp_core.__version__)"],
                            check=False, wait_s=60)
        return res.out.strip()[:40] if res.ok else ""

    # ------------------------------------------------------------------ lifecycle
    async def suspend(self, t: Target, adopted: bool = False) -> None:
        t.check(self.root, adopted)
        async with self.lock(t.name):
            await self._stop_runners(t)
            await self.sh(self.compose(t, "stop"), wait_s=300)

    async def resume(self, t: Target, adopted: bool = False) -> None:
        t.check(self.root, adopted)
        async with self.lock(t.name):
            await self.sh(self.compose(t, "up", "-d"), wait_s=900)
            await self.wait_healthy(t)

    async def set_limits(self, t: Target, spec: F.TenantSpec) -> None:
        t.check(self.root, adopted=False)
        async with self.lock(t.name):
            env = self.tenant_env(t)
            images = {k: v for k, v in env.items() if k in F.RELEASE_KEYS}
            self.write_files(t, spec, images)
            await self.sh(self.compose(t, "up", "-d"), wait_s=900)
            await self.wait_healthy(t)

    async def _stop_runners(self, t: Target) -> None:
        res = await self.sh(["docker", "ps", "-q", "--filter",
                             f"label=selfmcp.prefix={t.project}"], check=False, wait_s=60)
        ids = res.out.split()
        if ids:
            await self.sh(["docker", "stop", "-t", "20", *ids], check=False, wait_s=300)

    async def delete_to_trash(self, t: Target) -> str:
        """Stop and remove the stack's containers and networks, archive every volume it
        owns into ``<root>/trash/<name>-<time>/`` and remove a volume only after its
        archive was read back. The tenant folder (with its secrets) moves there too."""
        t.check(self.root, adopted=False)
        async with self.lock(t.name):
            stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(self.clock()))
            trash = Path(self.root) / "trash" / f"{t.name}-{stamp}"
            trash.mkdir(parents=True, exist_ok=False)
            os.chmod(trash, 0o700)
            await self._stop_runners(t)
            res = await self.sh(["docker", "ps", "-aq", "--filter",
                                 f"label=selfmcp.prefix={t.project}"], check=False)
            if res.out.split():
                await self.sh(["docker", "rm", "-f", *res.out.split()], check=False)
            if Path(t.dir, ".env").exists():  # noqa: ASYNC240 - one stat
                await self.sh(self.compose(t, "down", "--remove-orphans"), wait_s=600)
            nets = await self.sh(["docker", "network", "ls", "-q", "--filter",
                                  f"label=selfmcp.prefix={t.project}"], check=False)
            for n in nets.out.split():
                await self.sh(["docker", "network", "rm", n], check=False)
            volumes = await self.volumes_of(t.project)
            manifest: dict[str, Any] = {"tenant": t.name, "project": t.project,
                                        "volumes": [], "deleted_at": self.clock()}
            for vol in volumes:
                await self.sh(["docker", "run", "--rm", "--network", "none",
                               "-v", f"{vol}:/v:ro", "-v", f"{trash}:/out",
                               "--entrypoint", "tar", self.helper_image,
                               "czf", f"/out/{vol}.tar.gz", "-C", "/v", "."], wait_s=3600)
                await self.sh(["docker", "run", "--rm", "--network", "none",
                               "-v", f"{trash}:/out:ro", "--entrypoint", "tar",
                               self.helper_image, "tzf", f"/out/{vol}.tar.gz"], wait_s=3600)
                await self.sh(["docker", "volume", "rm", vol], wait_s=120)
                manifest["volumes"].append(vol)
            if Path(t.dir).exists():  # noqa: ASYNC240 - one stat
                shutil.move(t.dir, trash / "stack")
            fw = Path(self.fw_dir) / f"t-{t.name}"
            if fw.exists():
                shutil.move(str(fw), trash / "fw")
            _write(trash / "manifest.json", json.dumps(manifest, indent=2) + "\n", 0o600)
            return trash.name

    async def volumes_of(self, project: str) -> list[str]:
        out: set[str] = set()
        for label in (f"com.docker.compose.project={project}", f"selfmcp.prefix={project}"):
            res = await self.sh(["docker", "volume", "ls", "-q", "--filter",
                                 f"label={label}"], check=False)
            out |= set(res.out.split())
        res = await self.sh(["docker", "volume", "ls", "-q"], check=False)
        out |= {v for v in res.out.split() if v.startswith(f"{project}-")}
        return sorted(out)

    def trash_list(self) -> list[dict[str, Any]]:
        d = Path(self.root) / "trash"
        out = []
        for p in sorted(d.glob("*")) if d.exists() else []:
            size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            try:
                man = json.loads((p / "manifest.json").read_text())
            except (OSError, ValueError):
                man = {}
            out.append({"id": p.name, "tenant": man.get("tenant", ""), "bytes": size,
                        "deleted_at": man.get("deleted_at")})
        return out

    async def purge(self, trash_id: str) -> None:
        """The explicit second step: remove one trash entry for good."""
        if not TRASH_RE.match(trash_id):
            raise OpError("bad trash id")
        p = Path(self.root) / "trash" / trash_id
        if not p.is_dir():
            raise OpError("no such trash entry")
        await asyncio.to_thread(shutil.rmtree, p)

    # ------------------------------------------------------------------ updates
    async def update(self, t: Target, images: dict[str, str], *, adopted: bool = False,
                     limit_s: float | None = None) -> dict[str, Any]:
        """Point one stack at the release's images: ``up -d``, health gate, rollback to the
        previous ``.env`` when the app does not come back (migrations are expand-only, so
        the old images run on the migrated database; ARCH §1.1, ADR 0076)."""
        t.check(self.root, adopted)
        async with self.lock(t.name):
            await self.ensure_images(images)
            env_path = Path(t.dir) / ".env"
            old = env_path.read_text()
            env = F.parse_env(old)
            before = {k: env.get(k, "") for k in images}
            if all(env.get(k) == v for k, v in images.items()):
                return {"changed": False, "version": await self.app_version(t)}
            new = _set_env(old, images)
            _write(env_path, new, 0o600)
            try:
                await self.sh(self.compose(t, "up", "-d"), wait_s=900)
                await self.wait_healthy(t, limit_s)
            except Exception as exc:
                _write(env_path, old, 0o600)
                await self.sh(self.compose(t, "up", "-d"), check=False, wait_s=900)
                try:
                    await self.wait_healthy(t, limit_s)
                    state = "rolled back"
                except Exception:
                    state = "rolled back, but the app is still not healthy"
                return {"changed": False, "error": str(exc)[:300], "state": state,
                        "images": before}
            return {"changed": True, "version": await self.app_version(t)}

    # ------------------------------------------------------------------ front
    async def write_front(self, text: str) -> None:
        async with self.front_lock:
            d = Path(self.root) / "front"
            d.mkdir(parents=True, exist_ok=True)
            self.sync_welcome()
            cur = d / "Caddyfile"
            if cur.exists() and cur.read_text() == text:
                return
            new = d / "Caddyfile.next"
            _write(new, text, 0o644)
            running = (await self.sh(["docker", "inspect", "-f", "{{.State.Running}}",
                                      self.front_container], check=False)).out.strip()
            if running == "true":
                await self.sh(["docker", "exec", self.front_container, "caddy", "validate",
                               "--config", "/etc/selfmcp-front/Caddyfile.next",
                               "--adapter", "caddyfile"], wait_s=60)
            os.replace(new, cur)
            if running == "true":
                await self.sh(["docker", "exec", self.front_container, "caddy", "reload",
                               "--config", "/etc/selfmcp-front/Caddyfile",
                               "--adapter", "caddyfile"], wait_s=60)

    def sync_welcome(self) -> None:
        dst = Path(self.root) / "front" / "welcome"
        dst.mkdir(parents=True, exist_ok=True)
        for f in self.welcome_dir.iterdir():
            if f.is_file() and f.suffix in (".html", ".js", ".css", ".svg"):
                data = f.read_bytes()
                if not (dst / f.name).exists() or (dst / f.name).read_bytes() != data:
                    (dst / f.name).write_bytes(data)
                    os.chmod(dst / f.name, 0o644)

    # ------------------------------------------------------------------ numbers
    async def usage(self, t: Target) -> dict[str, Any]:
        """Counts from the tenant's own ``/_cloud/usage`` (inside its app container)."""
        token = F.parse_env(_read(Path(t.dir) / "app.env")).get("SELFMCP_CLOUD_USAGE_TOKEN", "")
        if not token:
            return {"error": "no usage token"}
        code = ("import json,os,urllib.request as u;"
                "r=u.Request('http://127.0.0.1:8000/_cloud/usage',headers={'Authorization':"
                "'Bearer '+os.environ['T']});print(u.urlopen(r,wait_s=5).read().decode())")
        res = await self.sh(["docker", "exec", "-e", "T", t.container("app"), "python", "-c",
                             code], check=False, wait_s=30, env={"T": token})
        if not res.ok:
            return {"error": "unreachable"}
        try:
            data: dict[str, Any] = json.loads(res.out)
            return data
        except ValueError:
            return {"error": "bad answer"}

    async def stats(self) -> dict[str, Any]:
        now = self.clock()
        if self._stats_cache and now - self._stats_cache[0] < 20:
            return self._stats_cache[1]
        res = await self.sh(["docker", "ps", "-a", "--format",
                             '{{.Names}}\t{{.State}}\t{{.Label "com.docker.compose.project"}}'
                             '\t{{.Label "selfmcp.prefix"}}'], check=False)
        by_name: dict[str, tuple[str, str]] = {}
        for line in res.out.splitlines():
            parts = [*line.split("\t"), "", "", "", ""][:4]
            name, state, proj, prefix = parts
            by_name[name] = (state, proj or prefix)
        st = await self.sh(["docker", "stats", "--no-stream", "--format",
                            "{{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}"], check=False, wait_s=60)
        projects: dict[str, dict[str, Any]] = {}
        for name, (state, proj) in by_name.items():
            p = projects.setdefault(proj, {"containers": 0, "running": 0, "mem_mb": 0.0,
                                           "cpu_pct": 0.0, "runners": 0})
            p["containers"] += 1
            p["running"] += state == "running"
            if name.startswith(f"{proj}-run-"):
                p["runners"] += state == "running"
        for line in st.out.splitlines():
            parts = line.split("\t")
            if len(parts) != 3 or parts[0] not in by_name:
                continue
            proj = by_name[parts[0]][1]
            projects[proj]["mem_mb"] += _mb(parts[1].split("/")[0])
            projects[proj]["cpu_pct"] += _pct(parts[2])
        out = {"projects": projects, "host": host_facts(self.root), "at": now}
        self._stats_cache = (now, out)
        return out

    async def disk(self) -> dict[str, int]:
        """Bytes per project (volumes), from ``docker system df -v``; cached 10 minutes."""
        now = self.clock()
        if self._disk_cache and now - self._disk_cache[0] < 600:
            return self._disk_cache[1]
        res = await self.sh(["docker", "system", "df", "-v", "--format", "{{json .}}"],
                            check=False, wait_s=300)
        labels = await self.sh(["docker", "volume", "ls", "--format",
                                '{{.Name}}\t{{.Label "com.docker.compose.project"}}'
                                '\t{{.Label "selfmcp.prefix"}}'], check=False)
        owner = {}
        for line in labels.out.splitlines():
            parts = [*line.split("\t"), "", "", ""][:3]
            owner[parts[0]] = parts[1] or parts[2]
        out: dict[str, int] = {}
        try:
            data = json.loads(res.out.strip().splitlines()[0]) if res.out.strip() else {}
        except ValueError:
            data = {}
        for v in data.get("Volumes") or []:
            name = v.get("Name", "")
            proj = owner.get(name, "")
            if not proj:
                continue
            out[proj] = out.get(proj, 0) + _bytes(str(v.get("Size", "0")))
        self._disk_cache = (now, out)
        return out


def host_facts(root: str) -> dict[str, Any]:
    mem: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, v = line.partition(":")
            mem[k] = int(v.split()[0]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        load = os.getloadavg()[0]
        cpus = os.cpu_count() or 1
    except OSError:
        load, cpus = 0.0, 1
    try:
        du = shutil.disk_usage(root if Path(root).exists() else "/")
        disk = {"total_mb": du.total // 2**20, "free_mb": du.free // 2**20}
    except OSError:
        disk = {"total_mb": 0, "free_mb": 0}
    return {"mem_total_mb": mem.get("MemTotal", 0), "mem_available_mb": mem.get("MemAvailable", 0),
            "swap_free_mb": mem.get("SwapFree", 0), "load1": round(load, 2), "cpus": cpus,
            **disk}


def _read(p: Path) -> str:
    try:
        return p.read_text()
    except FileNotFoundError:
        return ""


def _write(p: Path, text: str, mode: int) -> None:
    tmp = p.with_name(f".{p.name}.tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    os.replace(tmp, p)


def _set_env(text: str, values: dict[str, str]) -> str:
    seen: set[str] = set()
    lines = []
    for line in text.splitlines():
        k = line.partition("=")[0].strip()
        if k in values and not line.lstrip().startswith("#"):
            lines.append(f"{k}={values[k]}")
            seen.add(k)
        else:
            lines.append(line)
    lines += [f"{k}={v}" for k, v in values.items() if k not in seen]
    return "\n".join(lines) + "\n"


_UNITS = {"b": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12, "kib": 1024, "mib": 2**20,
          "gib": 2**30, "tib": 2**40}


def _bytes(s: str) -> int:
    m = re.match(r"^\s*([\d.]+)\s*([a-zA-Z]*)", s)
    if not m:
        return 0
    return int(float(m.group(1)) * _UNITS.get(m.group(2).lower() or "b", 1))


def _mb(s: str) -> float:
    return _bytes(s) / 2**20


def _pct(s: str) -> float:
    try:
        return float(s.strip().rstrip("%"))
    except ValueError:
        return 0.0


async def _https_get(host: str, ip: str, verify: bool) -> int:
    """GET https://<host>/healthz; with ``ip`` the connection goes there (SNI and Host stay
    ``host``), so the check does not depend on this container's DNS."""
    import httpx

    async with httpx.AsyncClient(verify=verify, timeout=20) as c:
        if ip:
            r = await c.get(f"https://{ip}/healthz", headers={"Host": host},
                            extensions={"sni_hostname": host})
        else:
            r = await c.get(f"https://{host}/healthz")
        return r.status_code
