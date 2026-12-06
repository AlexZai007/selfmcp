"""Validated provisioning input. Everything the provisioner does is derived from this.

Validation happens before any SSH connection: bad hostnames, non-HTTPS ACME URLs,
missing CA files, unsafe deploy paths or env keys are rejected up front.
"""

from __future__ import annotations

import re
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

ProvisionEnv = Literal["prod", "fakevps"]
ImageName = Literal["app", "postgres", "caddy", "vaultd", "runner_python", "runner_node",
                    "egress_proxy", "backup", "updater", "orchestrator"]

# Let's Encrypt directories (ARCH §13.4: staging first, then production).
LE_STAGING = "https://acme-staging-v02.api.letsencrypt.org/directory"
LE_PRODUCTION = "https://acme-v02.api.letsencrypt.org/directory"
ACME_URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+(?::\d+)?/[\x21-\x7e]*$")

_LABEL = r"(?!-)[A-Za-z0-9-]{1,63}(?<!-)"
HOSTNAME_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]*$")
ENV_KEY_RE = re.compile(r"^SELFMCP_[A-Z0-9_]+$")
DEPLOY_DIR_RE = re.compile(r"^/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+$")
OVERLAY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Characters that would break out of a Caddyfile token or comment out the rest of a line.
CADDY_UNSAFE = frozenset('{}#"`\'\\')

# Keys the provisioner owns in the compose .env; app_env may not override them.
RESERVED_APP_ENV = frozenset({
    "SELFMCP_DATABASE_URL", "SELFMCP_PUBLIC_URL", "SELFMCP_ENV", "SELFMCP_MODE",
    "SELFMCP_HOST", "SELFMCP_PORT", "SELFMCP_DATA_DIR",
})

# Container memory limits the owner may raise on a bigger host (ADR 0095). The defaults in
# compose.yaml fit the 2 GB budget (ARCH §1.2); keys -> ``SELFMCP_<KEY>_MEM_LIMIT``.
MemService = Literal["app", "worker", "orchestrator"]
MEM_LIMIT_RANGE: dict[str, tuple[int, int]] = {
    "app": (256, 4096), "worker": (192, 4096), "orchestrator": (128, 1024)}

DEFAULT_IMAGES: dict[ImageName, str] = {
    "app": "selfmcp-app:dev",
    "postgres": "pgvector/pgvector:0.8.1-pg16",
    "caddy": "caddy:2.10.2-alpine",
}


# vaultd (ADR 0049 #7): an overlay of the stack, on by default from M5 (ADR 0064).
VAULTD_IMAGE = "selfmcp-vaultd:dev"
VAULTD_OVERLAYS = ("compose.vaultd.yaml", "compose.peers.yaml")


# Backups (ADR 0078): with an image named ``backup`` the provisioner places the runner
# overlay, the host job and its two timers. Without one (no published image yet, B8) no
# backup runs, and the installer's cleanup stays off (it needs a successful backup).
BACKUP_OVERLAY = "compose.backup.yaml"
BACKUP_SCRIPT = "/usr/local/sbin/selfmcp-backup"
BACKUP_UNITS = ("selfmcp-backup.service", "selfmcp-backup.timer",
                "selfmcp-backup-check.service", "selfmcp-backup-check.timer")

# The updater (ADR 0076, wired in ADR 0082): with an image named ``updater`` the
# provisioner places its overlay, pins the image and the feed, and generates its API token
# once. `selfmcp-updater init` needs a signed release.json, so it waits for B8.
UPDATER_OVERLAY = "compose.updater.yaml"
# Export/import one-shots (ADR 0075): `-f compose.ops.yaml` raises the memory limit for
# Argon2id; always shipped next to compose.yaml, never in COMPOSE_FILE.
OPS_OVERLAY = "compose.ops.yaml"


# Connector images (ADR 0032): deployed only with ``connectors: true``. The orchestrator
# itself runs from the app image. runner_node is optional (node sources need it).
CONNECTOR_IMAGES: dict[ImageName, str] = {
    "runner_python": "selfmcp-runner-python:dev",
    "egress_proxy": "selfmcp-egress-proxy:dev",
}


def is_hostname(value: str) -> bool:
    return len(value) <= 253 and bool(HOSTNAME_RE.match(value))


class ConfigError(ValueError):
    pass


class ImageSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ref: str
    # Local ``docker save`` archive. When set, the image is uploaded and loaded instead
    # of pulled (used for the locally built app image and for air-gapped tests).
    archive: Path | None = None

    @field_validator("ref")
    @classmethod
    def _ref(cls, v: str) -> str:
        if not IMAGE_RE.match(v) or ".." in v:
            raise ValueError(f"invalid image reference: {v!r}")
        return v

    @field_validator("archive")
    @classmethod
    def _archive(cls, v: Path | None) -> Path | None:
        if v is not None and not v.is_file():
            raise ValueError(f"image archive not found: {v}")
        return v


class ReleaseFiles(BaseModel):
    """The signed release this install deploys (``provision.release``): the updater is
    initialised with these exact files (``steps.updater_init``), so the server starts on
    the release channel at this release's seq."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    seq: int = Field(ge=1)
    channel: Literal["stable", "alpha"]
    release_json: str
    signature: str
    key: str


def _default_images() -> dict[ImageName, ImageSpec]:
    return {k: ImageSpec(ref=v) for k, v in DEFAULT_IMAGES.items()}


class ProvisionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # --- where and how to log in
    host: str
    port: int = Field(22, ge=1, le=65535)
    user: str = "root"
    password: SecretStr | None = None
    admin_user: str = "selfmcp"
    key_path: Path = Path("~/.ssh/selfmcp_ed25519")
    known_hosts_path: Path = Path("~/.selfmcp/known_hosts")
    reset_host_key: bool = False

    # --- what to deploy
    env: ProvisionEnv = "prod"
    # The owner's own domain (optional). With ``hostname_chain`` it is the first candidate
    # of the hostname/TLS chain; without it, the fixed site name (M1 behaviour).
    site_address: str | None = None
    # Hostname/TLS chain (ARCH §13.4, ADR 0064): own domain (A record checked) ->
    # ``<ip-dashed>.sslip.io`` -> certificate for the IP itself; each one staging first.
    hostname_chain: bool = True
    # The owner asked to change the hostname (panel "change hostname"): walk the chain from
    # its first candidate. Otherwise a re-run keeps the recorded working hostname.
    hostname_change: bool = False
    # The address clients and the ACME CA reach (default: ``host`` when it is an IP).
    public_ip: IPv4Address | IPv6Address | None = None
    acme_staging_ca: str | None = LE_STAGING
    acme_staging_root: Path | None = None
    # Production CA. Chain mode: None = Let's Encrypt. Fixed mode: None = Caddy's default.
    acme_ca: str | None = None
    acme_root: Path | None = None
    acme_email: str | None = None
    # Root that the served production certificate must chain to (test CAs only; None =
    # the server's system trust store).
    tls_verify_root: Path | None = None
    tls_timeout: float = Field(180.0, gt=0, le=1800)
    # Test-only (env=fakevps): names the laptop-side resolver answers instead of DNS.
    dns_overrides: dict[str, IPv4Address | IPv6Address] = Field(default_factory=dict)
    # Test-only (env=fakevps): server port -> local port of the laptop probe (published
    # ports of the bed). Without it a fake VPS skips the probe.
    probe_port_map: dict[int, int] = Field(default_factory=dict)
    # vaultd overlay + its own database role + the worker's own uid (ADR 0049, 0064).
    vault: bool = True
    # Where compose.vaultd.yaml and compose.peers.yaml are (default: ``bundle_dir`` itself
    # in an installed wheel, else the repository's packages/vaultd next to it).
    vault_bundle_dir: Path | None = None
    fail2ban: bool = True
    extra_hosts: dict[str, IPv4Address | IPv6Address] = Field(default_factory=dict)
    deploy_dir: str = "/opt/selfmcp"
    bundle_dir: Path
    images: dict[ImageName, ImageSpec] = Field(default_factory=_default_images)
    app_env: dict[str, str] = Field(default_factory=dict)
    # Test-only (env=fakevps): extra files copied to <deploy_dir>/overlay/. A
    # ``compose.yaml`` among them is added to COMPOSE_FILE (e.g. the e2e remote fixture).
    overlay: dict[str, Path] = Field(default_factory=dict)
    # Connector runtime (ADR 0032): orchestrator service, runner images, the runner
    # firewall watcher on the host. Off until the runner images are published (M6).
    connectors: bool = False
    # Release feed the updater reads (ADR 0076; https or oci in prod, ADR 0106: the
    # project publishes oci://ghcr.io/<owner>/selfmcp-feed). Empty = no feed:
    # the updater runs, reports "unreachable" and applies nothing.
    updater_feed: str = ""
    # The signed release the images come from (prod default, ADR 0106 note); None = images
    # given explicitly (source checkout, tests): the updater is not initialised.
    release: ReleaseFiles | None = None
    # MB per service (app, worker, orchestrator); empty = compose.yaml's 2 GB defaults
    mem_limits: dict[MemService, int] = Field(default_factory=dict)
    healthz_timeout: float = Field(180.0, gt=0, le=1800)

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        try:
            IPv4Address(v)
            return v
        except ValueError:
            pass
        try:
            IPv6Address(v)
            return v
        except ValueError:
            pass
        if not is_hostname(v):
            raise ValueError(f"host must be an IP address or a hostname: {v!r}")
        return v

    @field_validator("user", "admin_user")
    @classmethod
    def _user(cls, v: str) -> str:
        if not USER_RE.match(v):
            raise ValueError(f"invalid user name: {v!r}")
        return v

    @field_validator("key_path", "known_hosts_path")
    @classmethod
    def _expand(cls, v: Path) -> Path:
        return v.expanduser()

    @field_validator("site_address")
    @classmethod
    def _site(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not is_hostname(v) or "." not in v:
            raise ValueError(f"site_address must be a fully qualified hostname: {v!r}")
        return v.lower()

    @field_validator("acme_ca", "acme_staging_ca")
    @classmethod
    def _acme_ca(cls, v: str | None) -> str | None:
        if v is not None and (not ACME_URL_RE.match(v) or CADDY_UNSAFE & set(v)):
            raise ValueError("ACME CA must be an https:// directory URL")
        return v

    @field_validator("acme_root", "acme_staging_root", "tls_verify_root")
    @classmethod
    def _acme_root(cls, v: Path | None) -> Path | None:
        if v is None:
            return v
        if not v.is_file() or b"-----BEGIN CERTIFICATE-----" not in v.read_bytes():
            raise ValueError(f"not a PEM certificate file: {v}")
        return v

    @field_validator("acme_email")
    @classmethod
    def _email(cls, v: str | None) -> str | None:
        if v is not None and (not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", v)
                              or CADDY_UNSAFE & set(v)):
            raise ValueError("acme_email is not an e-mail address")
        return v

    @field_validator("extra_hosts", "dns_overrides")
    @classmethod
    def _extra_hosts(cls, v: dict[str, Any]) -> dict[str, Any]:
        for name in v:
            if not is_hostname(name):
                raise ValueError(f"invalid hostname {name!r}")
        return {k.lower(): ip for k, ip in v.items()}

    @field_validator("probe_port_map")
    @classmethod
    def _probe_map(cls, v: dict[int, int]) -> dict[int, int]:
        for a, b in v.items():
            if a not in (80, 443) or not 1 <= b <= 65535:
                raise ValueError("probe_port_map maps 80/443 to a local port")
        return v

    @field_validator("vault_bundle_dir")
    @classmethod
    def _vault_bundle(cls, v: Path | None) -> Path | None:
        if v is not None:
            for name in VAULTD_OVERLAYS:
                if not (v / name).is_file():
                    raise ValueError(f"vault_bundle_dir {v} lacks {name}")
        return v

    @field_validator("deploy_dir")
    @classmethod
    def _deploy_dir(cls, v: str) -> str:
        if not DEPLOY_DIR_RE.match(v) or "/../" in v + "/" or "/./" in v + "/" or v == "/":
            raise ValueError(f"deploy_dir must be an absolute, plain path: {v!r}")
        return v

    @field_validator("bundle_dir")
    @classmethod
    def _bundle(cls, v: Path) -> Path:
        for name in ("compose.yaml", "Caddyfile.tmpl", "app-start.sh"):
            if not (v / name).is_file():
                raise ValueError(f"bundle_dir {v} lacks {name}")
        return v

    @field_validator("images")
    @classmethod
    def _images(cls, v: dict[ImageName, ImageSpec]) -> dict[ImageName, ImageSpec]:
        merged = _default_images()
        merged.update(v)
        return merged

    @model_validator(mode="before")
    @classmethod
    def _vault_image(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("vault", True):
            images = dict(data.get("images") or {})
            images.setdefault("vaultd", {"ref": VAULTD_IMAGE})
            data = {**data, "images": images}
        return data

    @model_validator(mode="before")
    @classmethod
    def _connector_images(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("connectors"):
            images = dict(data.get("images") or {})
            for name, ref in CONNECTOR_IMAGES.items():
                images.setdefault(name, {"ref": ref})
            data = {**data, "images": images}
        return data

    @field_validator("app_env")
    @classmethod
    def _app_env(cls, v: dict[str, str]) -> dict[str, str]:
        for key, value in v.items():
            if not ENV_KEY_RE.match(key):
                raise ValueError(f"app_env key must look like SELFMCP_NAME: {key!r}")
            if key in RESERVED_APP_ENV:
                raise ValueError(f"app_env may not set {key}; the provisioner owns it")
            if "\n" in value or "\r" in value or "\x00" in value:
                raise ValueError(f"app_env value for {key} must be a single line")
        return v

    @field_validator("mem_limits")
    @classmethod
    def _mem_limits(cls, v: dict[MemService, int]) -> dict[MemService, int]:
        for name, mb in v.items():
            lo, hi = MEM_LIMIT_RANGE[name]
            if not lo <= mb <= hi:
                raise ValueError(f"mem_limits.{name} must be {lo}-{hi} MB")
        return v

    @field_validator("overlay")
    @classmethod
    def _overlay(cls, v: dict[str, Path]) -> dict[str, Path]:
        for name, path in v.items():
            if not OVERLAY_NAME_RE.match(name) or name.startswith("."):
                raise ValueError(f"overlay: invalid file name {name!r}")
            if not path.is_file():
                raise ValueError(f"overlay: {name} source not found: {path}")
        return v

    @model_validator(mode="after")
    def _cross(self) -> ProvisionConfig:
        if self.overlay and self.env != "fakevps":
            raise ValueError("overlay is test-only (env=fakevps)")
        if self.acme_root is not None and self.acme_ca is None:
            raise ValueError("acme_root needs acme_ca")
        if self.env == "prod" and self.app_env.get("SELFMCP_USE_FAKES", "").lower() in (
                "1", "true", "yes"):
            raise ValueError("SELFMCP_USE_FAKES is not allowed in prod")
        extra = set(self.images) - set(DEFAULT_IMAGES) - {"vaultd", "backup", "updater",
                                                          "orchestrator"}
        if extra and not self.connectors:
            raise ValueError(f"images {sorted(extra)} need connectors: true")
        if (self.env == "prod" and self.updater_feed
                and not self.updater_feed.startswith(("https://", "oci://"))):
            raise ValueError("updater_feed must be an https:// or oci:// URL in prod")
        if self.updater_feed and "updater" not in self.images:
            raise ValueError("updater_feed needs an updater image")
        if self.release is not None and (not self.updater_feed
                                         or "updater" not in self.images):
            raise ValueError("release needs an updater image and updater_feed")
        if "vaultd" in self.images and not self.vault:
            raise ValueError("image vaultd needs vault: true")
        if self.vault and self.vault_overlay_dir is None:
            raise ValueError("vault: true needs vault_bundle_dir (compose.vaultd.yaml, "
                             "compose.peers.yaml)")
        if self.env != "fakevps" and (self.dns_overrides or self.probe_port_map
                                      or self.tls_verify_root):
            raise ValueError("dns_overrides, probe_port_map and tls_verify_root are "
                             "test-only (env=fakevps)")
        if not self.hostname_chain and self.site_address is None:
            raise ValueError("without hostname_chain a site_address is required")
        if self.hostname_chain and self.public_address is None:
            raise ValueError("the hostname chain needs public_ip when host is a name")
        if self.acme_staging_root is not None and self.acme_staging_ca is None:
            raise ValueError("acme_staging_root needs acme_staging_ca")
        if self.user == self.admin_user and self.user != "root":
            raise ValueError("admin_user must differ from the initial login user")
        return self

    @property
    def public_address(self) -> IPv4Address | IPv6Address | None:
        """The server's public IP: ``public_ip``, else ``host`` when it is an IP."""
        if self.public_ip is not None:
            return self.public_ip
        for kind in (IPv4Address, IPv6Address):
            try:
                return kind(self.host)
            except ValueError:
                continue
        return None

    @property
    def vault_overlay_dir(self) -> Path | None:
        if self.vault_bundle_dir is not None:
            return self.vault_bundle_dir
        # the wheel ships the overlays inside the bundle (ADR 0070); a source checkout
        # keeps them in packages/vaultd next to deploy/
        for guess in (self.bundle_dir, self.bundle_dir.parent / "packages" / "vaultd"):
            if all((guess / n).is_file() for n in VAULTD_OVERLAYS):
                return guess
        return None

    @property
    def public_url(self) -> str:
        """Fixed mode only; the chain decides the URL on the server (``hostname``)."""
        return f"https://{self.site_address}"


def load_settings(path: Path) -> dict[str, Any]:
    """A provisioning settings file (YAML or JSON) as a mapping, relative paths resolved
    against the file's folder. Used by ``load_config`` and by ``selfmcp-install start
    --provision-settings`` (image archives built from a source checkout, the connector
    profile)."""
    try:
        raw = yaml.safe_load(path.read_text("utf-8")) or {}
    except (OSError, yaml.YAMLError) as e:
        raise ConfigError(f"{path.name} could not be read ({type(e).__name__})") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    if "password" in raw:
        raise ConfigError("never put the SSH password in a file; use --password-stdin")
    base = path.parent
    for name, src in list((raw.get("overlay") or {}).items()):
        if isinstance(src, str):
            raw["overlay"][name] = str((base / src).resolve())
    for key in ("key_path", "known_hosts_path", "acme_root", "acme_staging_root",
                "tls_verify_root", "bundle_dir", "vault_bundle_dir", "release_key"):
        if isinstance(raw.get(key), str) and not raw[key].startswith("~"):
            raw[key] = str((base / raw[key]).resolve())
    for spec in (raw.get("images") or {}).values():
        if isinstance(spec, dict) and isinstance(spec.get("archive"), str):
            spec["archive"] = str((base / spec["archive"]).resolve())
    return raw


def load_config(path: Path, **overrides: Any) -> ProvisionConfig:
    """Load YAML; relative paths in it resolve against the file's directory."""
    raw = load_settings(path)
    raw.update({k: v for k, v in overrides.items() if v is not None})
    return ProvisionConfig.model_validate(raw)
