"""API models of the orchestrator (pydantic). Everything a caller sends is validated here;
container bodies are built only from these models plus fixed settings (ARCH §4.8)."""

from __future__ import annotations

import ipaddress
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from selfmcp_core.netdeny import DENY_NETS, host_problem, network_denied

INSTANCE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
# Same rule as core's ``selfmcp_core.connectors._text.CONNECTOR_ID`` and the server registry
# (copied, not imported: the orchestrator image installs core with --no-deps for
# ``selfmcp_core.netdeny`` only; a test keeps them equal).
CONNECTOR_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
GIT_URL_RE = re.compile(r"^(https?|ssh)://[A-Za-z0-9._~%@:\[\]-]+(/[A-Za-z0-9._~%/+-]*)?$")
VOLUME_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
KEY_RE = re.compile(r"^[0-9a-f]{16,64}$")
LABEL = r"(?!-)[a-z0-9-]{1,63}(?<!-)"
HOST_RE = re.compile(rf"^(\*\.)?{LABEL}(\.{LABEL})*(:\d{{1,5}})?$")
VOLUME_PATH_PREFIXES = ("/var/lib/", "/data/")
# Env names the orchestrator sets itself; a spec may never override them.
RESERVED_ENV = frozenset({"HOME", "PATH", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy",
                          "https_proxy", "NO_PROXY", "no_proxy", "NODE_USE_ENV_PROXY",
                          "LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH", "NODE_OPTIONS"})
RESERVED_ENV_PREFIX = "SELFMCP_"

# Never reachable through a CIDR rule: the shared deny list (``selfmcp_core.netdeny``,
# ARCH §4.8). Documentation ranges (TEST-NET) are harmless and allowed for tests.
FORBIDDEN_NETS = DENY_NETS

RunMode = Literal["on_demand", "service"]
EgressMode = Literal["none", "allow", "public"]
Runtime = Literal["python", "node", "oci"]
InstallKind = Literal["npm", "pypi", "git", "local", "oci"]
RunnerState = Literal["starting", "running", "stopping", "stopped", "backoff", "error",
                      "needs_start"]

TMPFS_DEFAULT_MB = 64
TMPFS_CAP_MB = 256
ON_DEMAND_DEFAULT = (160, 0.5, 128)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _instance(v: str) -> str:
    if not INSTANCE_RE.match(v):
        raise ValueError("instance id: lowercase letter, then [a-z0-9_], at most 32 chars")
    return v


def _connector(v: str) -> str:
    if not CONNECTOR_RE.match(v):
        raise ValueError("connector id: lowercase letter, then [a-z0-9-], at most 40 chars")
    return v


class Limits(Strict):
    memory_mb: int = Field(160, ge=16, le=4096)
    cpus: float = Field(0.5, gt=0, le=4)
    pids: int = Field(128, ge=8, le=4096)


class VolumeSpec(Strict):
    name: str
    path: str
    size_mb: int = Field(200, ge=1, le=100_000)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not VOLUME_NAME_RE.match(v):
            raise ValueError("volume name: [a-z][a-z0-9_-]{0,31}")
        return v

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        parts = v.split("/")
        if (not v.startswith(VOLUME_PATH_PREFIXES) or ".." in parts or "//" in v
                or len(v) > 200 or not re.fullmatch(r"[A-Za-z0-9_./-]+", v)):
            raise ValueError("volume path must be under /var/lib/ or /data/")
        return v.rstrip("/")


class Network(Strict):
    egress: EgressMode = "none"
    cidrs: tuple[str, ...] = ()   # allow: firewall accept rules (any protocol)
    hosts: tuple[str, ...] = ()   # allow: egress proxy names (exact or one-label wildcard)

    @field_validator("cidrs")
    @classmethod
    def _cidrs(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        out = []
        for c in v:
            net = ipaddress.ip_network(c, strict=False)
            if network_denied(net) or net.prefixlen < (8 if net.version == 4 else 16):
                raise ValueError(f"CIDR not allowed: {c}")
            out.append(str(net))
        return tuple(out)

    @field_validator("hosts")
    @classmethod
    def _hosts(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        out = []
        for h in v:
            h = h.strip().lower().rstrip(".")
            if not HOST_RE.match(h):
                raise ValueError(f"not a host name: {h!r}")
            try:
                ipaddress.ip_address(h.rsplit(":", 1)[0])
            except ValueError:
                pass
            else:
                raise ValueError("IP literals go in cidrs, not hosts")
            # Docker service names stay allowed here (test registries); the egress proxy
            # refuses whatever private address they resolve to.
            problem = host_problem(h.rsplit(":", 1)[0], internal_ok=True)
            if problem:
                raise ValueError(f"{h!r}: {problem}")
            out.append(h)
        return tuple(out)

    @model_validator(mode="after")
    def _only_allow(self) -> Network:
        if self.egress != "allow" and (self.cidrs or self.hosts):
            raise ValueError("cidrs/hosts are only valid with egress 'allow'")
        return self


class RunSpec(Strict):
    """One instance's run container. ``artifact`` is the key an install returned."""

    instance: str
    connector: str
    mode: RunMode = "on_demand"
    runtime: Runtime
    artifact: str | None = None          # install key (python/node)
    image: str | None = None             # oci: the pinned digest ref from the install
    command: tuple[str, ...] = Field(min_length=1, max_length=64)
    env: dict[str, str] = Field(default_factory=dict)
    # M2a stub (ARCH §4.11): resolved secret env values travel in the request over the core
    # network; M3 replaces them with env refs resolved by vaultd for the orchestrator peer.
    secret_env: dict[str, str] = Field(default_factory=dict, repr=False)
    limits: Limits = Limits()
    tmpfs_mb: int = Field(TMPFS_DEFAULT_MB, ge=8, le=TMPFS_CAP_MB)
    idle_stop_min: int = Field(15, ge=1, le=240)
    volumes: tuple[VolumeSpec, ...] = Field((), max_length=8)
    network: Network = Network()
    event_types: tuple[str, ...] = Field((), max_length=64)
    output_slots: tuple[str, ...] = Field((), max_length=32)

    @field_validator("instance")
    @classmethod
    def _inst(cls, v: str) -> str:
        return _instance(v)

    @field_validator("connector")
    @classmethod
    def _conn(cls, v: str) -> str:
        return _connector(v)

    @field_validator("artifact")
    @classmethod
    def _artifact(cls, v: str | None) -> str | None:
        if v is not None and not KEY_RE.match(v):
            raise ValueError("artifact key must be hex")
        return v

    @field_validator("command")
    @classmethod
    def _command(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if any(len(a) > 4096 or "\x00" in a for a in v):
            raise ValueError("command argument too long or contains NUL")
        return v

    @field_validator("env", "secret_env")
    @classmethod
    def _env(cls, v: dict[str, str]) -> dict[str, str]:
        if len(v) > 64:
            raise ValueError("at most 64 env vars")
        for k, val in v.items():
            if (not ENV_NAME_RE.match(k) or k in RESERVED_ENV
                    or k.startswith(RESERVED_ENV_PREFIX)):
                raise ValueError(f"env name not allowed: {k}")
            if len(val) > 32_768 or "\x00" in val:
                raise ValueError(f"env value too long or contains NUL: {k}")
        return v

    @field_validator("event_types", "output_slots")
    @classmethod
    def _names(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for n in v:
            if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", n):
                raise ValueError(f"bad name: {n!r}")
        return v

    @model_validator(mode="after")
    def _consistent(self) -> RunSpec:
        if self.runtime == "oci":
            if not self.image or "@sha256:" not in self.image:
                raise ValueError("oci runtime needs an image pinned by digest")
        elif not self.artifact:
            raise ValueError("python/node runtime needs an artifact key")
        if self.event_types and self.mode != "service":
            raise ValueError("only service connectors may emit events")
        names = [v.name for v in self.volumes]
        paths = [v.path for v in self.volumes]
        if len(set(names)) != len(names) or len(set(paths)) != len(paths):
            raise ValueError("duplicate volume name or path")
        if set(self.env) & set(self.secret_env):
            raise ValueError("env and secret_env overlap")
        return self


class InstallSpec(Strict):
    """One-shot install. Exactly the fields of its ``kind`` are used."""

    kind: InstallKind
    connector: str
    identifier: str | None = None       # npm/pypi package
    version: str | None = None
    registry_url: str | None = None     # npm registry (verdaccio in tests)
    index_url: str | None = None        # pypi index (pypiserver in tests)
    url: str | None = None              # git
    commit: str | None = None           # git, full SHA
    build: Literal["python", "node"] | None = None   # git/local
    source_b64: str | None = Field(None, repr=False, max_length=40 * 1024 * 1024)  # local
    source_sha256: str | None = None
    image: str | None = None            # oci: repo@sha256:... or repo:tag (resolved)
    files: dict[str, str] = Field(default_factory=dict)   # lockfiles for npm/pypi
    allow_scripts: bool = False         # owner-approved install scripts (never for `ai`)
    hosts: tuple[str, ...] = ()         # registry / git hosts the install may reach

    @field_validator("connector")
    @classmethod
    def _conn(cls, v: str) -> str:
        return _connector(v)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str | None) -> str | None:
        # never an option (`--upload-pack=...`), never ext::/file:// transports
        if v is not None and (len(v) > 2048 or not GIT_URL_RE.match(v)
                              or not urlsplit(v).hostname):
            raise ValueError("git url must be http(s):// or ssh:// with a host name")
        return v

    @field_validator("hosts")
    @classmethod
    def _hosts(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return Network(egress="allow", hosts=v).hosts

    @field_validator("files")
    @classmethod
    def _files(cls, v: dict[str, str]) -> dict[str, str]:
        allowed = {"package.json", "package-lock.json", "requirements.txt"}
        if set(v) - allowed:
            raise ValueError(f"only {sorted(allowed)} may be supplied")
        if sum(len(x) for x in v.values()) > 8 * 1024 * 1024:
            raise ValueError("files too large")
        return v

    @model_validator(mode="after")
    def _by_kind(self) -> InstallSpec:
        k = self.kind
        if k in ("npm", "pypi") and not (self.identifier and self.version):
            raise ValueError(f"{k} needs identifier and version")
        if k == "git" and not (self.url and self.commit and self.build):
            raise ValueError("git needs url, commit and build")
        if k == "git" and not re.fullmatch(r"[0-9a-f]{40}", self.commit or ""):
            raise ValueError("git is pinned by a full commit SHA, never a branch")
        if k == "local" and not (self.source_b64 and self.source_sha256 and self.build):
            raise ValueError("local needs source_b64, source_sha256 and build")
        if k == "oci" and not self.image:
            raise ValueError("oci needs image")
        return self


class InstallResult(BaseModel):
    id: str
    state: Literal["queued", "running", "done", "error"]
    connector: str
    kind: InstallKind
    artifact: str | None = None
    pin: str | None = None
    image: str | None = None
    lock_name: str | None = None
    lock_sha256: str | None = None
    lock_text: str | None = None
    error: str | None = None
    log: str = ""


class RunnerStatus(BaseModel):
    instance: str
    connector: str
    mode: RunMode
    state: RunnerState
    container: str | None = None
    socket: str | None = None          # path relative to the bridge-sockets volume
    app_token: str | None = Field(None, repr=False)
    started_at: float | None = None
    last_used: float | None = None
    restarts: int = 0
    last_exit: int | None = None
    error: str | None = None
    memory_mb: int = 0
    over_quota: tuple[str, ...] = ()


class RemoveResult(BaseModel):
    instance: str
    volumes: list[dict[str, object]]
