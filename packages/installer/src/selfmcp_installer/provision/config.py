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
ImageName = Literal["app", "postgres", "caddy", "runner_python", "runner_node", "egress_proxy"]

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

DEFAULT_IMAGES: dict[ImageName, str] = {
    "app": "selfmcp-app:dev",
    "postgres": "pgvector/pgvector:0.8.1-pg16",
    "caddy": "caddy:2.10.2-alpine",
}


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
    site_address: str
    acme_ca: str | None = None
    acme_root: Path | None = None
    acme_email: str | None = None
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
    def _site(cls, v: str) -> str:
        if not is_hostname(v) or "." not in v:
            raise ValueError(f"site_address must be a fully qualified hostname: {v!r}")
        return v.lower()

    @field_validator("acme_ca")
    @classmethod
    def _acme_ca(cls, v: str | None) -> str | None:
        if v is not None and (
                not re.match(r"^https://[A-Za-z0-9.-]+(?::\d+)?/[\x21-\x7e]*$", v)
                or CADDY_UNSAFE & set(v)):
            raise ValueError("acme_ca must be an https:// directory URL")
        return v

    @field_validator("acme_root")
    @classmethod
    def _acme_root(cls, v: Path | None) -> Path | None:
        if v is None:
            return v
        if not v.is_file() or b"-----BEGIN CERTIFICATE-----" not in v.read_bytes():
            raise ValueError(f"acme_root must be a PEM certificate file: {v}")
        return v

    @field_validator("acme_email")
    @classmethod
    def _email(cls, v: str | None) -> str | None:
        if v is not None and (not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", v)
                              or CADDY_UNSAFE & set(v)):
            raise ValueError("acme_email is not an e-mail address")
        return v

    @field_validator("extra_hosts")
    @classmethod
    def _extra_hosts(cls, v: dict[str, Any]) -> dict[str, Any]:
        for name in v:
            if not is_hostname(name):
                raise ValueError(f"extra_hosts: invalid hostname {name!r}")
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
        extra = set(self.images) - set(DEFAULT_IMAGES)
        if extra and not self.connectors:
            raise ValueError(f"images {sorted(extra)} need connectors: true")
        if self.user == self.admin_user and self.user != "root":
            raise ValueError("admin_user must differ from the initial login user")
        return self

    @property
    def public_url(self) -> str:
        return f"https://{self.site_address}"


def load_config(path: Path, **overrides: Any) -> ProvisionConfig:
    """Load YAML; relative paths in it resolve against the file's directory."""
    raw = yaml.safe_load(path.read_text("utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    if "password" in raw:
        raise ConfigError("never put the SSH password in a file; use --password-stdin")
    base = path.parent
    for name, src in list((raw.get("overlay") or {}).items()):
        if isinstance(src, str):
            raw["overlay"][name] = str((base / src).resolve())
    for key in ("key_path", "known_hosts_path", "acme_root", "bundle_dir"):
        if isinstance(raw.get(key), str) and not raw[key].startswith("~"):
            raw[key] = str((base / raw[key]).resolve())
    for spec in (raw.get("images") or {}).values():
        if isinstance(spec, dict) and isinstance(spec.get("archive"), str):
            spec["archive"] = str((base / spec["archive"]).resolve())
    raw.update({k: v for k, v in overrides.items() if v is not None})
    return ProvisionConfig.model_validate(raw)
