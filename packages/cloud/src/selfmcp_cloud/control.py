"""The control plane's logic (ADR 0104): sign-up with an invite, tenant records, the front
proxy's routes, capacity, numbers for the console, rolling updates. The web routes are a
thin layer over this; the host is reached only through the provisioner client."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from selfmcp_cloud import front, names
from selfmcp_cloud.config import CloudConfig
from selfmcp_cloud.store import Store, Tenant
from selfmcp_cloud.web.client import Provisioner, ProvisionerError

log = logging.getLogger("selfmcp.cloud")
SETUP_TOKEN_S = 2 * 3600 - 300   # the app's setup token lives two hours


class SignupError(ValueError):
    """Shown to the tester as is."""


@dataclass
class Capacity:
    ok: bool
    reason: str = ""
    available_mb: int = 0


Resolver = Callable[[str], set[str]]


def dns_resolver(host: str) -> set[str]:
    try:
        return {str(a[4][0]) for a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except OSError:
        return set()


class Control:
    def __init__(self, cfg: CloudConfig, store: Store, prov: Provisioner, *,
                 resolver: Resolver = dns_resolver, clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.store = store
        self.prov = prov
        self.resolver = resolver
        self.clock = clock
        self._resolving: tuple[float, list[str]] | None = None
        self._stats: dict[str, Any] = {}
        self._usage: dict[str, dict[str, Any]] = {}
        self._disk: dict[str, int] = {}
        self.rollout: dict[str, Any] = {"state": "idle", "log": []}
        self._bg: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------------ domains
    def resolving_domains(self) -> list[str]:
        """Domains whose names point at this host (checked once a minute). Without a
        configured address every domain counts."""
        now = self.clock()
        if self._resolving and now - self._resolving[0] < 60:
            return self._resolving[1]
        if not self.cfg.public_ip:
            out = list(self.cfg.domains)
        else:
            out = [d for d in self.cfg.domains
                   if self.cfg.public_ip in self.resolver(f"admin.{d}")
                   and self.cfg.public_ip in self.resolver(d)]
        self._resolving = (now, out)
        return out

    def primary_domain(self) -> str:
        live = self.resolving_domains()
        if live:
            return live[0]
        if not self.cfg.domains:
            raise SignupError("This host has no domain configured.")
        return self.cfg.domains[-1]

    def site_url(self) -> str:
        return f"https://{self.primary_domain()}"

    def admin_url(self) -> str:
        return f"https://admin.{self.primary_domain()}"

    def telemetry_endpoint(self) -> str:
        d = self.cfg.domains[0] if self.cfg.domains else ""
        return f"https://{d}" if d else ""

    # ------------------------------------------------------------------ front
    def front_config(self) -> front.FrontConfig:
        doms = self.cfg.domains
        routes = []
        for t in self.store.tenants(live_only=True):
            hosts = set(names.tenant_hosts(t.name, doms)) | set(t.aliases) | {t.primary_host}
            routes.append(front.TenantRoute(
                name=t.name, port=t.port, primary_host=t.primary_host,
                hosts=tuple(sorted(hosts)), suspended=t.status == "suspended"))
        claimed = {h for r in routes for h in r.hosts}
        return front.FrontConfig(
            site_hosts=tuple(h for h in names.site_hosts(doms) if h not in claimed),
            admin_hosts=tuple(h for h in names.admin_hosts(doms) if h not in claimed),
            tenants=tuple(routes),
            web_port=self.cfg.web_port, telemetry_upstream=self.cfg.telemetry_upstream,
            tls=self.cfg.tls, acme_email=self.cfg.acme_email, acme_ca=self.cfg.acme_ca,
            rate_limit=self.cfg.rate_limit)

    async def sync_front(self) -> None:
        await self.prov.call("/v1/front", {"caddyfile": front.render(self.front_config())})

    def tls_allowed(self, host: str) -> bool:
        return front.allowed(self.front_config(), host)

    # ------------------------------------------------------------------ capacity
    async def capacity(self) -> Capacity:
        live = [t for t in self.store.tenants(live_only=True) if not t.adopted]
        if len(live) >= self.cfg.max_tenants:
            return Capacity(False, "The beta is full right now.")
        try:
            st = await self.stats()
        except ProvisionerError:
            return Capacity(False, "The host is not answering right now. Try again in a few "
                                   "minutes.")
        host = st.get("host", {})
        avail = int(host.get("mem_available_mb", 0)) + min(int(host.get("swap_free_mb", 0)),
                                                           512)
        if avail < self.cfg.tenant_reserve_mb:
            return Capacity(False, "The server is out of memory for a new SelfMCP right now. "
                                   "The host has been told; try again later.", avail)
        if int(host.get("free_mb", 0)) and int(host.get("free_mb", 0)) < 3072:
            return Capacity(False, "The server is out of disk space for a new SelfMCP right "
                                   "now. Try again later.", avail)
        return Capacity(True, "", avail)

    # ------------------------------------------------------------------ sign-up
    def check_invite(self, code: str) -> int:
        inv = self.store.invite_by_code(code)
        if inv is None or not inv.usable(self.clock()):
            raise SignupError("This invite code is not valid. Check it, or ask the person "
                              "who invited you for a new one.")
        return inv.id

    def tenant_for_signup(self, sid: str) -> Tenant | None:
        row = self.store.signup(sid)
        if row is None or not row["tenant"]:
            return None
        return self.store.tenant(row["tenant"])

    async def claim_name(self, sid: str, raw_name: str) -> Tenant:
        row = self.store.signup(sid)
        if row is None:
            raise SignupError("Your sign-up session expired. Enter the invite code again.")
        if row["tenant"]:
            t = self.store.tenant(row["tenant"])
            if t is not None:
                return t
        name = names.check_name(raw_name, self.store.taken_names())
        cap = await self.capacity()
        if not cap.ok:
            raise SignupError(cap.reason)
        if not self.store.use_invite(row["invite_id"]):
            raise SignupError("This invite code was used up or revoked meanwhile.")
        dom = self.primary_domain()
        project = names.project_of(name)
        t = Tenant(name=name, status="provisioning", project=project,
                   dir=f"{self.cfg.root}/tenants/{name}",
                   port=self.store.free_port(self.cfg.first_port),
                   primary_host=f"{name}.{dom}", invite_id=row["invite_id"],
                   limits=self.default_limits())
        try:
            self.store.add_tenant(t)
        except Exception as exc:  # a race on the name or port
            self.store.unuse_invite(row["invite_id"])
            raise SignupError("That name was taken a moment ago. Pick another.") from exc
        self.store.signup_set(sid, tenant=name)
        self.store.audit("tester", "tenant.signup", f"{name} invite={row['invite_id']}")
        await self.start_create(t)
        return t

    def default_limits(self) -> dict[str, Any]:
        d = self.cfg.defaults
        return {"app_mb": d.app_mb, "worker_mb": d.worker_mb,
                "orchestrator_mb": d.orchestrator_mb, "postgres_mb": d.postgres_mb,
                "cpus": d.cpus, "service_budget_mb": d.service_budget_mb,
                "disk_mb": d.disk_mb, "max_mcps": d.max_mcps}

    def _body(self, t: Tenant) -> dict[str, Any]:
        return {"name": t.name, "project": t.project, "dir": t.dir, "adopted": t.adopted,
                "port": t.port, "public_url": t.url, "host": t.primary_host,
                "limits": t.limits, "telemetry_endpoint": self.telemetry_endpoint()}

    async def start_create(self, t: Tenant) -> None:
        self.store.update_tenant(t.name, status="provisioning", last_error="")
        self.store.event(t.name, "create", "running", "provisioning started")
        try:
            await self.sync_front()
            await self.prov.call("/v1/tenants/create", self._body(t))
        except ProvisionerError as exc:
            self.store.update_tenant(t.name, status="failed", last_error=str(exc))
            self.store.event(t.name, "create", "failed", str(exc))

    async def progress(self, t: Tenant) -> dict[str, Any]:
        """The provisioning job as the sign-up page shows it; finishes the record."""
        try:
            job = await self.prov.call(f"/v1/jobs/{t.name}")
        except ProvisionerError as exc:
            return {"state": "running", "steps": [], "error": "", "note": str(exc)}
        state = job.get("state")
        if state == "none" and t.status == "provisioning" and \
                self.clock() - t.updated_at > 120:
            msg = "The host restarted while your SelfMCP was being made. Try again."
            self.store.update_tenant(t.name, status="failed", last_error=msg)
            return {"state": "failed", "steps": [], "error": msg}
        if state == "done" and t.status == "provisioning":
            res = job.get("result") or {}
            self.store.update_tenant(t.name, status="ready",
                                     version=str(res.get("version") or ""))
            self._remember_token(t.name, str(res.get("setup_token") or ""))
            self.store.event(t.name, "create", "done", "ready")
        elif state == "failed" and t.status == "provisioning":
            self.store.update_tenant(t.name, status="failed",
                                     last_error=str(job.get("error") or ""))
            self.store.event(t.name, "create", "failed", str(job.get("error") or ""))
        return {"state": state, "steps": job.get("steps") or [], "error": job.get("error", "")}

    def _remember_token(self, tenant: str, token: str) -> None:
        if not token:
            return
        self.store._x("UPDATE signup SET setup_token=?, setup_token_at=? WHERE tenant=?",
                      (token, self.clock(), tenant))

    def setup_link(self, t: Tenant, sid: str) -> str:
        row = self.store.signup(sid)
        if row is None or t.setup_done or not row["setup_token"]:
            return ""
        if self.clock() - float(row["setup_token_at"]) > SETUP_TOKEN_S:
            return ""
        return welcome_link(t, row["setup_token"])

    async def new_setup_link(self, t: Tenant) -> str:
        res = await self.prov.call("/v1/tenants/setup-token", self._body(t), wait_s=120)
        token = str(res.get("setup_token") or "")
        self._remember_token(t.name, token)
        self.store.audit("system", "tenant.setup_link", t.name)
        return welcome_link(t, token)

    async def retry(self, t: Tenant) -> None:
        if t.status != "failed":
            return
        cap = await self.capacity()
        if not cap.ok:
            raise SignupError(cap.reason)
        await self.start_create(t)

    # ------------------------------------------------------------------ owner actions
    async def adopt(self, *, name: str, dir: str, project: str, port: int,
                    primary_host: str, aliases: list[str]) -> Tenant:
        if not names.NAME_RE.match(name):
            raise SignupError("bad name")
        existing = self.store.tenant(name)
        if existing is None:
            t = Tenant(name=name, status="ready", project=project, dir=dir, port=port,
                       primary_host=primary_host, aliases=aliases, adopted=True,
                       setup_done=True)
            self.store.add_tenant(t)
        else:
            self.store.update_tenant(name, primary_host=primary_host, aliases=aliases,
                                     port=port, dir=dir, project=project)
        self.store.audit("owner", "tenant.adopt", f"{name} {project} {dir}")
        await self.sync_front()
        t2 = self.store.tenant(name)
        assert t2 is not None
        return t2

    async def suspend(self, t: Tenant) -> None:
        await self.prov.call("/v1/tenants/suspend", self._body(t), wait_s=400)
        self.store.update_tenant(t.name, status="suspended")
        self.store.audit("owner", "tenant.suspend", t.name)
        await self.sync_front()

    async def resume(self, t: Tenant) -> None:
        await self.prov.call("/v1/tenants/resume", self._body(t), wait_s=900)
        self.store.update_tenant(t.name, status="ready")
        self.store.audit("owner", "tenant.resume", t.name)
        await self.sync_front()

    async def set_limits(self, t: Tenant, limits: dict[str, Any]) -> None:
        from selfmcp_cloud.provisioner.files import Limits

        lim = Limits.from_dict(limits, Limits.from_dict(t.limits)).as_dict()
        body = self._body(t) | {"limits": lim}
        await self.prov.call("/v1/tenants/limits", body, wait_s=900)
        self.store.update_tenant(t.name, limits=lim)
        self.store.audit("owner", "tenant.limits", f"{t.name} {lim}")

    async def delete(self, t: Tenant) -> str:
        """Stop + archive to the host's trash; the name becomes free again."""
        if t.adopted:
            raise SignupError("The owner's own SelfMCP cannot be deleted here.")
        self.store.update_tenant(t.name, status="deleting")
        await self.sync_front()
        try:
            res = await self.prov.call("/v1/tenants/delete", self._body(t), wait_s=7200)
        except ProvisionerError as exc:
            self.store.update_tenant(t.name, status="failed", last_error=str(exc))
            raise
        trash = str(res.get("trash") or "")
        self.store.update_tenant(t.name, status="trashed", trash=trash)
        self.store.rename_away(t.name, f"{t.name}~{int(self.clock())}")
        self.store.audit("owner", "tenant.delete", f"{t.name} -> trash/{trash}")
        await self.sync_front()
        return trash

    async def purge(self, trash_id: str) -> None:
        await self.prov.call("/v1/trash/purge", {"id": trash_id}, wait_s=600)
        self.store._x("UPDATE tenant SET status='purged' WHERE trash=?", (trash_id,))
        self.store.audit("owner", "trash.purge", trash_id)

    # ------------------------------------------------------------------ numbers
    async def stats(self) -> dict[str, Any]:
        st = await self.prov.call("/v1/stats", wait_s=90)
        self._stats = st
        return st

    async def refresh_usage(self) -> None:
        for t in self.store.tenants(live_only=True):
            if t.status not in ("ready", "updating"):
                continue
            try:
                u = await self.prov.call("/v1/tenants/usage", self._body(t), wait_s=40)
            except ProvisionerError as exc:
                u = {"error": str(exc)}
            u["at"] = self.clock()
            self._usage[t.name] = u
            if u.get("version") and u["version"] != t.version:
                self.store.update_tenant(t.name, version=str(u["version"]))
            if u.get("owner") is True and not t.setup_done:
                self.store.update_tenant(t.name, setup_done=True)
                self.store._x("UPDATE signup SET setup_token='' WHERE tenant=?", (t.name,))
        with contextlib.suppress(ProvisionerError):
            self._disk = {k: int(v) for k, v in
                          (await self.prov.call("/v1/disk", wait_s=300)).items()}

    def rows(self) -> list[dict[str, Any]]:
        projects = (self._stats or {}).get("projects", {})
        out = []
        for t in self.store.tenants():
            if t.status in ("trashed", "purged"):
                continue
            p = projects.get(t.project, {})
            u = self._usage.get(t.name, {})
            disk_mb = self._disk.get(t.project, 0) // 2**20
            quota = int(t.limits.get("disk_mb", 0) or 0)
            out.append({"t": t, "mem_mb": round(p.get("mem_mb", 0)),
                        "cpu_pct": round(p.get("cpu_pct", 0), 1),
                        "containers": f"{p.get('running', 0)}/{p.get('containers', 0)}",
                        "runners": p.get("runners", 0), "disk_mb": disk_mb,
                        "disk_quota_mb": quota, "over_quota": bool(quota and disk_mb > quota),
                        "mcps": u.get("mcps"), "calls_24h": u.get("calls_24h"),
                        "last_call_at": u.get("last_call_at"),
                        "online": bool(u.get("calls_10m")), "usage_error": u.get("error"),
                        "events": self.store.events(t.name, 5)})
        return out

    # ------------------------------------------------------------------ rollout
    def start_rollout(self) -> bool:
        if self.rollout.get("state") == "running":
            return False
        self.rollout = {"state": "running", "log": [], "started": self.clock()}
        task = asyncio.get_running_loop().create_task(self._rollout())
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return True

    async def _rollout(self) -> None:
        """One stack at a time, testers first and the owner's own last; stops at the first
        stack that does not come back healthy (it is rolled back by the provisioner)."""
        order = sorted((t for t in self.store.tenants(live_only=True)
                        if t.status == "ready"), key=lambda t: (t.adopted, t.created_at))
        logs: list[str] = self.rollout["log"]
        self.store.audit("owner", "rollout.start", ",".join(t.name for t in order))
        for t in order:
            self.store.update_tenant(t.name, status="updating")
            try:
                res = await self.prov.call("/v1/tenants/update", self._body(t), wait_s=1800)
            except ProvisionerError as exc:
                res = {"error": str(exc), "changed": False}
            self.store.update_tenant(t.name, status="ready")
            if res.get("error"):
                logs.append(f"{t.name}: {res.get('state', 'failed')}: {res['error']}")
                self.store.event(t.name, "update", "failed", str(res["error"]))
                self.rollout["state"] = "stopped"
                self.store.audit("owner", "rollout.stopped", t.name)
                return
            if res.get("version"):
                self.store.update_tenant(t.name, version=str(res["version"]))
            what = f"updated to {res.get('version')}" if res.get("changed") else "already current"
            logs.append(f"{t.name}: {what}")
            self.store.event(t.name, "update", "done", logs[-1])
        self.rollout["state"] = "done"
        self.store.audit("owner", "rollout.done")

    # ------------------------------------------------------------------ background
    async def tick(self) -> None:
        for t in self.store.tenants(live_only=True):
            if t.status == "provisioning":
                await self.progress(t)

    async def loop(self) -> None:
        last_usage = 0.0
        last_domains: list[str] = []
        first = True
        while True:
            try:
                await self.tick()
                doms = self.resolving_domains()
                if first or doms != last_domains:
                    await self.sync_front()
                    last_domains, first = doms, False
                if self.clock() - last_usage > 60:
                    await self.stats()
                    await self.refresh_usage()
                    last_usage = self.clock()
            except Exception:
                log.warning("background tick failed", exc_info=True)
            await asyncio.sleep(3)


def welcome_link(t: Tenant, token: str) -> str:
    return f"{t.url}/_cloud/welcome/#t={token}"


def connect_lines(t: Tenant) -> dict[str, str]:
    mcp = f"{t.url}/mcp"
    return {
        "url": mcp,
        "claude_code": f"claude mcp add --transport http self {mcp}",
        "codex": f"codex mcp add self --url {mcp}",
        "claude_ai": mcp,
        "panel": f"{t.url}/panel",
    }
