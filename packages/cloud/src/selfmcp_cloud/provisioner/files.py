"""The files of one tenant stack (ADR 0104). Pure functions, deterministic output.

A tenant folder holds the stack bundle (``compose.yaml`` and its overlays, the same files
the installer deploys) plus three files written here:

- ``.env``: compose interpolation, project name, profiles (``connectors`` only: no Caddy,
  the host's front proxy serves the tenant), image refs from the release, secrets that
  are generated once and kept.
- ``app.env``: extra settings of app, worker and orchestrator (orchestrator prefix and
  volumes of its own, statistics endpoint, MCP quota, the usage token).
- ``compose.tenant.yaml``: limits, the per-tenant runner firewall folder and the names of
  the volumes the orchestrator creates.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from typing import Any

BUNDLE_FILES = ("compose.yaml", "compose.vaultd.yaml", "compose.peers.yaml",
                "compose.ops.yaml", "app-start.sh", "db-migrate.sh", "local-bootstrap.sh")
SECRET_KEYS = ("POSTGRES_PASSWORD", "SELFMCP_APP_DB_PASSWORD", "SELFMCP_ORCH_TOKEN",
               "SELFMCP_VAULTD_DB_PASSWORD")
APP_SECRET_KEYS = ("SELFMCP_CLOUD_USAGE_TOKEN",)
# image refs a release sets (release.env); anything else in it is ignored
RELEASE_KEYS = ("SELFMCP_APP_IMAGE", "SELFMCP_VAULTD_IMAGE", "SELFMCP_POSTGRES_IMAGE",
                "SELFMCP_RUNNER_PYTHON_IMAGE", "SELFMCP_RUNNER_NODE_IMAGE",
                "SELFMCP_EGRESS_PROXY_IMAGE", "SELFMCP_ORCHESTRATOR_IMAGE")
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]*$")
VAULT_ROLE = "selfmcp_vault"


@dataclass(frozen=True)
class Limits:
    app_mb: int = 400
    worker_mb: int = 256
    orchestrator_mb: int = 192
    postgres_mb: int = 192
    cpus: float = 1.0
    service_budget_mb: int = 128
    disk_mb: int = 2048
    max_mcps: int = 10

    @classmethod
    def from_dict(cls, d: dict[str, Any], base: Limits | None = None) -> Limits:
        b = base or cls()
        vals: dict[str, Any] = {}
        for k in cls.__dataclass_fields__:
            v = d.get(k, getattr(b, k))
            vals[k] = float(v) if k == "cpus" else int(v)
        lim = cls(**vals)
        lim.check()
        return lim

    def check(self) -> None:
        if not (192 <= self.app_mb <= 8192 and 128 <= self.worker_mb <= 8192
                and 128 <= self.orchestrator_mb <= 2048 and 128 <= self.postgres_mb <= 4096
                and 0.1 <= self.cpus <= 16 and 0 <= self.service_budget_mb <= 8192
                and 256 <= self.disk_mb <= 1_000_000 and 0 <= self.max_mcps <= 500):
            raise ValueError("a limit is out of range")

    def as_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


@dataclass(frozen=True)
class TenantSpec:
    name: str
    project: str
    port: int
    public_url: str
    limits: Limits = field(default_factory=Limits)
    telemetry_endpoint: str = ""
    fw_dir: str = "/run/selfmcp-fw"


def parse_env(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip()
    return out


def release_images(text: str) -> dict[str, str]:
    out = {}
    for k, v in parse_env(text).items():
        if k in RELEASE_KEYS:
            if not IMAGE_RE.match(v) or ".." in v:
                raise ValueError(f"release.env: bad image reference for {k}")
            out[k] = v
    if "SELFMCP_APP_IMAGE" not in out:
        raise ValueError("release.env: SELFMCP_APP_IMAGE is missing")
    return out


def _kept(existing: dict[str, str], key: str) -> str:
    cur = existing.get(key, "")
    return cur if re.fullmatch(r"[0-9a-f]{32,}", cur) else secrets.token_hex(24)


def vault_url(password: str) -> str:
    return f"postgresql://{VAULT_ROLE}:{password}@postgres:5432/selfmcp"


def fw_subdir(spec: TenantSpec) -> str:
    return f"{spec.fw_dir}/t-{spec.name}"


def render_env(spec: TenantSpec, images: dict[str, str], existing: dict[str, str], *,
               vault_role: bool | None = None) -> str:
    v: dict[str, str] = {k: _kept(existing, k) for k in SECRET_KEYS}
    lim = spec.limits
    v.update({
        "COMPOSE_PROJECT_NAME": spec.project,
        "COMPOSE_PROFILES": "connectors",
        "COMPOSE_FILE": "compose.yaml:compose.vaultd.yaml:compose.peers.yaml:"
                        "compose.tenant.yaml",
        "SELFMCP_ENV": "prod",
        "SELFMCP_MODE": "cloud",
        "SELFMCP_PUBLIC_URL": spec.public_url,
        "SELFMCP_LOCAL_PORT": str(spec.port),
        "SELFMCP_APP_ENV_FILE": "./app.env",
        "SELFMCP_CONNECTORS_ORCHESTRATOR_URL": "http://orchestrator:8090",
        "SELFMCP_ORCH_FIREWALL": "host",
        "SELFMCP_DATA_VOLUME": f"{spec.project}_data",
        "SELFMCP_SERVICE_BUDGET_MB": str(lim.service_budget_mb),
        "SELFMCP_APP_MEM_LIMIT": f"{lim.app_mb}m",
        "SELFMCP_WORKER_MEM_LIMIT": f"{lim.worker_mb}m",
        "SELFMCP_ORCHESTRATOR_MEM_LIMIT": f"{lim.orchestrator_mb}m",
    })
    v.update(dict(sorted(images.items())))
    if vault_role is None:
        vault_role = "SELFMCP_VAULTD_DATABASE_URL" in existing
    if vault_role:
        v["SELFMCP_VAULTD_DATABASE_URL"] = vault_url(v["SELFMCP_VAULTD_DB_PASSWORD"])
    lines = [f"# Written by selfmcp-cloud for tenant {spec.name}. Secrets are generated once "
             "and kept; limits come from the console."]
    lines += [f"{k}={val}" for k, val in v.items()]
    return "\n".join(lines) + "\n"


def render_app_env(spec: TenantSpec, existing: dict[str, str]) -> str:
    v = {k: _kept(existing, k) for k in APP_SECRET_KEYS}
    v.update({
        "SELFMCP_ORCH_PREFIX": spec.project,
        "SELFMCP_ORCH_POLICY_VOLUME": f"{spec.project}-egress-policy",
        "SELFMCP_CONNECTORS_SERVICE_BUDGET_MB": str(spec.limits.service_budget_mb),
        "SELFMCP_CONNECTORS_MAX_INSTANCES": str(spec.limits.max_mcps),
    })
    if spec.telemetry_endpoint:
        v["SELFMCP_TELEMETRY_ENDPOINT"] = spec.telemetry_endpoint
    v["SELFMCP_TELEMETRY_TENANT"] = "1"   # heartbeat mode "cloud-tenant" (ADR 0105)
    lines = [f"# Extra settings for tenant {spec.name} (written by selfmcp-cloud)."]
    lines += [f"{k}={val}" for k, val in v.items()]
    return "\n".join(lines) + "\n"


def render_overlay(spec: TenantSpec) -> str:
    lim = spec.limits
    cpus = f"{lim.cpus:g}"
    sock = f"{spec.project}-bridge-sockets"

    def svc(name: str, mem: str | None, extra: str = "") -> str:
        out = f"  {name}:\n    cpus: {cpus}\n    pids_limit: 512\n"
        if mem:
            out += f"    mem_limit: {mem}\n"
        return out + extra

    return (
        f"# Written by selfmcp-cloud for tenant {spec.name} (ADR 0104). Do not edit: the\n"
        "# console changes the limits. No Caddy here: the host's front proxy serves it.\n"
        "services:\n"
        + svc("postgres", f"{lim.postgres_mb}m",
              '    command: ["postgres", "-c", "shared_buffers=32MB", "-c", '
              '"max_connections=30"]\n')
        + svc("app", None) + svc("worker", None) + svc("vaultd", None)
        + svc("orchestrator", None,
              "    environment:\n"
              f"      SELFMCP_ORCH_SOCKETS_VOLUME: {sock}\n"
              "    volumes:\n"
              f"      - {fw_subdir(spec)}:/run/selfmcp-fw\n")
        + "volumes:\n"
        "  bridge-sockets:\n"
        f"    name: {sock}\n"
    )


def render_all(spec: TenantSpec, images: dict[str, str], existing_env: dict[str, str],
               existing_app_env: dict[str, str], *,
               vault_role: bool | None = None) -> dict[str, str]:
    return {".env": render_env(spec, images, existing_env, vault_role=vault_role),
            "app.env": render_app_env(spec, existing_app_env),
            "compose.tenant.yaml": render_overlay(spec)}
