"""Connector manifest ``selfmcp.connector/v1`` (ARCH §4.2, ADR 0017, ADR 0020).

``parse_manifest`` is the only way in. Unknown keys are rejected, and any key that claims
trust is rejected with its own code (``trust_claim``): trust is derived from the source by
``selfmcp_core.connectors.trust``, never read from a manifest (ADR 0020 #2).
The model satisfies ``selfmcp_core.contracts.ConnectorManifest`` structurally.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
from collections.abc import Mapping
from fnmatch import fnmatchcase
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from selfmcp_core.connectors import _text as T
from selfmcp_core.contracts.connectors import ManifestRejected, is_reserved_tool
from selfmcp_core.contracts.types import (
    AuthKind,
    Effect,
    EgressMode,
    InstanceCardinality,
    Placement,
    RunMode,
    Transport,
)
from selfmcp_core.netdeny import host_problem

SCHEMA_ID = "selfmcp.connector/v1"
MAX_TITLE = 80
MAX_DESCRIPTION = 1000
MAX_TIMEOUT_S = 3600  # manifest cap; non-curated sources are cut to 900 (hints.py)

# Keys that would claim trust. Unknown keys are rejected anyway; these get a clear code.
TRUST_KEYS = frozenset({
    "trust", "trusted", "first_party", "firstparty", "first-party", "curated", "official",
    "verified", "badge", "trust_level", "trustlevel",
})


class ManifestInvalid(ManifestRejected):
    """The manifest failed validation. ``trust_claim`` is set when it tried to claim trust."""

    def __init__(self, errors: list[str], *, trust_claim: bool = False) -> None:
        self.errors = errors
        self.trust_claim = trust_claim
        if trust_claim:
            self.code = "trust_claim"
        super().__init__("; ".join(errors) or "invalid manifest")


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True,
                              str_strip_whitespace=False)


# ------------------------------------------------------------------ parts

class Publisher(_M):
    """A claim by the package author; shown as "claimed, not verified" below curated."""

    name: Annotated[str, Field(min_length=1, max_length=MAX_TITLE)]
    url: str | None = None


class Provenance(_M):
    """Where an imported manifest came from (``server.json`` fields with no runtime role)."""

    repository: dict[str, str] | None = None  # url, source, id, subfolder
    website_url: str | None = None
    icons: list[dict[str, Any]] = Field(default_factory=list)  # panel only
    alternates: list[dict[str, Any]] = Field(default_factory=list)  # packages/remotes not used
    meta: dict[str, Any] = Field(default_factory=dict)  # other ``_meta`` keys, kept as data
    schema_url: str | None = None


def _https_url(v: str, what: str, *, public: bool = False) -> str:
    """``public``: the app itself connects (remote MCP, OAuth), so local and private hosts
    are refused up front. Install-time URLs (git, registries) are fenced by the install
    container's network rules instead (ARCH §4.8)."""
    parts = urlsplit(v.replace("{", "x").replace("}", "x"))
    if parts.scheme != "https" or not parts.netloc:
        raise ValueError(f"{what} must be an https:// URL")
    if public and T.internal_host(parts.hostname or ""):
        raise ValueError(f"{what} must not point at a local or private address")
    if "@" in parts.netloc:  # user name or password: either can be the credential
        userinfo = v.split("://", 1)[1].split("/", 1)[0].rsplit("@", 1)[0]
        if not T.TEMPLATE_REF.fullmatch(userinfo) or not userinfo.startswith("{secret."):
            raise ValueError(f"{what} must not carry credentials (use a {{secret.x}} template)")
    if parts.fragment:
        raise ValueError(f"{what} must not have a fragment")
    return v


class _PackageSource(_M):
    identifier: str
    version: str | None = None
    registry_base_url: str | None = None
    runtime_hint: str | None = None
    file_sha256: str | None = None
    lock: str | None = None  # required at install; inferred drafts get it in the install step
    install_scripts: bool = False  # a review item; never for ai sources

    @field_validator("registry_base_url")
    @classmethod
    def _reg(cls, v: str | None) -> str | None:
        return None if v is None else _https_url(v, "registry_base_url")


class RemoteSource(_M):
    kind: Literal["remote"]
    url: str
    headers: dict[str, str] = Field(default_factory=dict)  # non-secret header templates

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return _https_url(v, "remote url", public=True)

    @field_validator("headers")
    @classmethod
    def _headers(cls, v: dict[str, str]) -> dict[str, str]:
        for k in v:
            if not T.HEADER_NAME.match(k):
                raise ValueError(f"bad header name {k!r}")
        return v


class NpmSource(_PackageSource):
    kind: Literal["npm"]

    @field_validator("identifier")
    @classmethod
    def _id(cls, v: str) -> str:
        if not T.NPM_NAME.match(v):
            raise ValueError(f"bad npm package name {v!r}")
        return v


class PypiSource(_PackageSource):
    kind: Literal["pypi"]

    @field_validator("identifier")
    @classmethod
    def _id(cls, v: str) -> str:
        if not T.PYPI_NAME.match(v):
            raise ValueError(f"bad PyPI package name {v!r}")
        return v


class OciSource(_M):
    kind: Literal["oci"]
    image: str
    version: str | None = None  # tag; resolved to ``digest`` and pinned at install
    digest: str | None = None
    registry_base_url: str | None = None

    @field_validator("image")
    @classmethod
    def _image(cls, v: str) -> str:
        if not T.OCI_REPO.match(v):
            raise ValueError(f"bad image name {v!r}")
        return v

    @field_validator("version")
    @classmethod
    def _tag(cls, v: str | None) -> str | None:
        if v is not None and not T.OCI_TAG.match(v):
            raise ValueError(f"bad image tag {v!r}")
        return v

    @field_validator("digest")
    @classmethod
    def _digest(cls, v: str | None) -> str | None:
        if v is not None and not T.OCI_DIGEST.match(v):
            raise ValueError("digest must be sha256:<64 hex>")
        return v


Build = Literal["python", "node", "dockerfile"]


def _rel_path(v: str, what: str) -> str:
    segs = v.replace("\\", "/").split("/")
    if not v or v.startswith("~") or ".." in segs or any(s == "" for s in segs[1:]):
        raise ValueError(f"bad {what} {v!r}")
    return v


class GitSource(_M):
    kind: Literal["git"]
    url: str
    commit: str | None = None  # pinned on review; a branch head is never installed
    subfolder: str | None = None
    build: Build | None = None
    lock: str | None = None
    install_scripts: bool = False

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return _https_url(v, "git url")

    @field_validator("commit")
    @classmethod
    def _commit(cls, v: str | None) -> str | None:
        if v is not None and not T.SHA_HEX.match(v):
            raise ValueError("commit must be a full commit SHA, never a branch or tag")
        return v

    @field_validator("subfolder")
    @classmethod
    def _sub(cls, v: str | None) -> str | None:
        return None if v is None else _rel_path(v, "subfolder")


class LocalSource(_M):
    kind: Literal["local"]
    path: str
    build: Build = "python"
    lock: str | None = None
    sha256: str | None = None  # tarball digest; set by core on upload, compared for trust
    install_scripts: bool = False

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return _rel_path(v, "path")

    @field_validator("sha256")
    @classmethod
    def _sha(cls, v: str | None) -> str | None:
        if v is not None and not T.SHA_HEX.match(v):
            raise ValueError("sha256 must be 64 hex characters")
        return v


Source = Annotated[RemoteSource | NpmSource | PypiSource | OciSource | GitSource | LocalSource,
                   Field(discriminator="kind")]


class Entrypoint(_M):
    command: str | None = None  # stdio launcher inside the runner image (python, node, ...)
    runtime_args: list[str] = Field(default_factory=list)
    args: list[str] = Field(default_factory=list)  # templates: {config.x} / {secret.y}
    env: dict[str, str] = Field(default_factory=dict)  # templates
    url: str | None = None  # streamable-http package: where it listens inside the runner
    headers: dict[str, str] = Field(default_factory=dict)  # streamable-http package headers

    @field_validator("env")
    @classmethod
    def _env(cls, v: dict[str, str]) -> dict[str, str]:
        for k in v:
            if not T.ENV_NAME.match(k):
                raise ValueError(f"bad env name {k!r}")
        return v


Inject = Literal["env", "header", "arg", "file"]


class SecretSlot(_M):
    name: str
    label: Annotated[str, Field(min_length=1, max_length=MAX_TITLE)]
    inject: Inject = "env"
    env: str | None = None
    header: str | None = None
    prefix: str | None = None  # e.g. "Bearer " for header slots
    required: bool = True
    output: bool = False  # written back by setup / secret_update (ARCH §4.5)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION)
    visible_in_process_list: bool = False  # secret-bearing arg (server.json import)

    @model_validator(mode="after")
    def _shape(self) -> SecretSlot:
        if not T.SLOT_NAME.match(self.name) or is_reserved_tool(self.name):
            raise ValueError(f"bad secret slot name {self.name!r}")
        if self.inject == "env" and not (self.env and T.ENV_NAME.match(self.env)):
            raise ValueError(f"secret {self.name}: inject env needs a valid env name")
        if self.inject == "header" and not (self.header and T.HEADER_NAME.match(self.header)):
            raise ValueError(f"secret {self.name}: inject header needs a header name")
        if self.inject != "env" and self.env is not None:
            raise ValueError(f"secret {self.name}: env only with inject env")
        if self.inject != "header" and (self.header is not None or self.prefix is not None):
            raise ValueError(f"secret {self.name}: header only with inject header")
        return self


class OAuthSpec(_M):
    authorization_server: str | None = None  # None: discovered from the remote (RFC 9728)
    scopes: list[str] = Field(default_factory=list)
    token_slot: str | None = None

    @field_validator("authorization_server")
    @classmethod
    def _as(cls, v: str | None) -> str | None:
        return None if v is None else _https_url(v, "authorization_server", public=True)


class AuthAlternative(_M):
    kind: AuthKind
    when: dict[str, str | list[str]] | None = None  # {"config.provider": [a, b]}
    oauth: OAuthSpec | None = None

    @model_validator(mode="after")
    def _shape(self) -> AuthAlternative:
        if self.oauth is not None and self.kind != "oauth":
            raise ValueError("auth: oauth block only with kind oauth")
        for k in self.when or {}:
            if not k.startswith("config."):
                raise ValueError(f"auth.when keys are config.<name>, got {k!r}")
        return self


class Limits(_M):
    memory_mb: Annotated[int, Field(ge=16, le=4096)] = 160
    cpus: Annotated[float, Field(gt=0, le=4)] = 0.5
    pids: Annotated[int, Field(ge=8, le=4096)] = 128


class Run(_M):
    mode: RunMode = "on_demand"
    limits: Limits = Field(default_factory=Limits)
    idle_stop_min: Annotated[int, Field(ge=1, le=240)] | None = None
    tmpfs_mb: Annotated[int, Field(ge=8, le=256)] = 64

    @model_validator(mode="after")
    def _shape(self) -> Run:
        if self.mode == "service" and self.idle_stop_min is not None:
            raise ValueError("run.idle_stop_min is for on_demand connectors only")
        return self


class Volume(_M):
    name: str
    path: str
    size_mb: Annotated[int, Field(ge=1, le=10240)] = 100
    backup: bool = False

    @model_validator(mode="after")
    def _shape(self) -> Volume:
        if not T.VOLUME_NAME.match(self.name):
            raise ValueError(f"bad volume name {self.name!r}")
        if not T.volume_path_ok(self.path):
            raise ValueError(f"volume {self.name}: bad mount path {self.path!r}; it must be "
                             f"under {' or '.join(T.VOLUME_PATH_PREFIXES)}")
        return self


class Network(_M):
    egress: EgressMode = "none"
    hosts: list[str] = Field(default_factory=list)  # CIDRs, host names, {config.x}

    @model_validator(mode="after")
    def _shape(self) -> Network:
        if self.egress != "allow" and self.hosts:
            raise ValueError("network.hosts only with egress allow")
        if self.egress == "allow" and not self.hosts:
            raise ValueError("network: egress allow needs hosts")
        for h in self.hosts:
            if T.template_refs(h):
                if not T.TEMPLATE_REF.fullmatch(h) or not h.startswith("{config."):
                    raise ValueError(f"network host template must be exactly {{config.x}}: {h!r}")
                continue
            if T.global_network(h) is None and not T.is_hostname(h, wildcard=True):
                raise ValueError(f"network: {h!r} is neither a public CIDR nor a host name")
            if T.global_network(h) is None and (problem := host_problem(h.lower())):
                raise ValueError(f"network: {h!r} is {problem}")
        return self


class Effects(_M):
    read: list[str] = Field(default_factory=list)  # globs over tool names
    write: list[str] = Field(default_factory=list)
    send: list[str] = Field(default_factory=list)

    def of(self, tool: str) -> Effect:
        """Declared effect; several matches -> the highest; unlisted -> send (ARCH §4.10)."""
        for eff in ("send", "write", "read"):
            if any(fnmatchcase(tool, g) for g in getattr(self, eff)):
                return eff  # type: ignore[return-value]
        return "send"


class ToolHint(_M):
    cold_start_pin: bool = False
    sensitive_output: bool = False
    long_running: bool = False
    timeout_s: Annotated[int, Field(ge=1, le=MAX_TIMEOUT_S)] | None = None
    tags_en: list[Annotated[str, Field(max_length=40)]] = Field(default_factory=list,
                                                                max_length=20)
    tags_ru: list[Annotated[str, Field(max_length=40)]] = Field(default_factory=list,
                                                                max_length=20)
    secret_args: list[str] = Field(default_factory=list)  # argument paths taking $secret refs


class EventDecl(_M):
    type: str
    sensitive: bool = False
    schema_: dict[str, Any] = Field(default_factory=lambda: {"type": "object"}, alias="schema")

    @field_validator("type")
    @classmethod
    def _type(cls, v: str) -> str:
        if not T.EVENT_TYPE.match(v) or is_reserved_tool(v):
            raise ValueError(f"bad event type {v!r}")
        return v


class Supersedes(_M):
    npm: str | None = None
    pypi: str | None = None
    oci: str | None = None
    remote: str | None = None  # URL prefix
    git: str | None = None  # https URL of the repository

    @model_validator(mode="after")
    def _one(self) -> Supersedes:
        set_ = [k for k in ("npm", "pypi", "oci", "remote", "git") if getattr(self, k)]
        if len(set_) != 1:
            raise ValueError("supersedes entries have exactly one of npm/pypi/oci/remote/git")
        return self

    @property
    def key(self) -> tuple[str, str]:
        for k in ("npm", "pypi", "oci", "remote", "git"):
            v = getattr(self, k)
            if v:
                return k, v
        raise AssertionError("unreachable")


# ------------------------------------------------------------------ config subset

_PRIMS = {"string", "number", "integer", "boolean"}
_STRING_FORMATS = {"email", "uri", "date", "date-time"}
_PROP_KEYS = {"type", "title", "description", "default", "enum", "enumNames", "oneOf",
              "minLength", "maxLength", "minimum", "maximum", "format", "items",
              "x-help-url", "x-placeholder", "minItems", "maxItems"}


def _check_config(schema: Mapping[str, Any], help_hosts: list[str]) -> list[str]:
    """Elicitation form subset (ARCH §4.2, F18): flat object of primitives / string arrays."""
    errs: list[str] = []
    extra = set(schema) - {"type", "properties", "required", "title", "description"}
    if extra:
        errs.append(f"config: unsupported keys {sorted(extra)}")
    if schema.get("type") != "object":
        errs.append("config: type must be object")
    props = schema.get("properties", {})
    if not isinstance(props, Mapping):
        return [*errs, "config.properties must be an object"]
    for name, p in props.items():
        where = f"config.{name}"
        if not isinstance(name, str) or not T.CONFIG_NAME.match(name):
            errs.append(f"{where}: bad property name")
            continue
        if not isinstance(p, Mapping):
            errs.append(f"{where}: must be an object")
            continue
        if set(p) - _PROP_KEYS:
            errs.append(f"{where}: unsupported keys {sorted(set(p) - _PROP_KEYS)}")
        typ = p.get("type")
        if typ == "array":
            items = p.get("items")
            if not isinstance(items, Mapping) or items.get("type") != "string" or \
                    set(items) - {"type", "enum"}:
                errs.append(f"{where}: arrays must be of strings")
        elif typ not in _PRIMS:
            errs.append(f"{where}: type must be string/number/integer/boolean/array")
        fmt = p.get("format")
        if fmt == "password":
            errs.append(f"{where}: secrets go in `secrets`, not config")
        elif fmt is not None and (typ != "string" or fmt not in _STRING_FORMATS):
            errs.append(f"{where}: unsupported format {fmt!r}")
        url = p.get("x-help-url")
        if url is not None:
            host = urlsplit(str(url)).hostname or ""
            if not str(url).startswith("https://") or host not in help_hosts:
                errs.append(f"{where}: x-help-url host {host!r} is not in help_hosts")
        for k in ("title", "description"):
            if isinstance(p.get(k), str) and T.hidden_chars(p[k]):
                errs.append(f"{where}.{k}: hidden characters")
    req = schema.get("required", [])
    if not isinstance(req, list) or any(r not in props for r in req):
        errs.append("config.required must list declared properties")
    return errs


# ------------------------------------------------------------------ the manifest

class Manifest(_M):
    schema_: Literal["selfmcp.connector/v1"] = Field(alias="schema")
    id: str
    registry_name: str | None = None
    title: Annotated[str, Field(min_length=1, max_length=MAX_TITLE)]
    description: Annotated[str, Field(min_length=1, max_length=MAX_DESCRIPTION)]
    version: Annotated[str, Field(min_length=1, max_length=64)]
    publisher: Publisher | None = None
    instances: InstanceCardinality = "single"
    source: Source
    transport: Transport = "stdio"
    entrypoint: Entrypoint = Field(default_factory=Entrypoint)
    config: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})
    secrets: list[SecretSlot] = Field(default_factory=list)
    auth: list[AuthAlternative] = Field(default_factory=lambda: [AuthAlternative(kind="none")],
                                        min_length=1)
    run: Run = Field(default_factory=Run)
    volumes: list[Volume] = Field(default_factory=list)
    network: Network = Field(default_factory=Network)
    effects: Effects = Field(default_factory=Effects)
    tool_hints: dict[str, ToolHint] = Field(default_factory=dict)
    events: list[EventDecl] = Field(default_factory=list)
    provides: list[Literal["notify"]] = Field(default_factory=list)
    help_hosts: list[str] = Field(default_factory=list)
    account_kind: Annotated[str, Field(max_length=40)] | None = None
    supersedes: list[Supersedes] = Field(default_factory=list)
    requires_core: str | None = None
    placement: Placement = "server"
    provenance: Provenance | None = None

    @model_validator(mode="after")
    def _cross(self) -> Manifest:
        errs: list[str] = []
        if not T.CONNECTOR_ID.match(self.id) or self.id.startswith("__"):
            errs.append(f"id {self.id!r}: lower-case slug, max 40 characters")
        for where, text in self._reviewer_texts():
            hid = T.hidden_chars(text)
            if hid:
                errs.append(f"{where}: hidden characters {hid}")
        errs += _check_config(self.config, self.help_hosts)
        cfg = set(self.config.get("properties", {}))
        slots = [s.name for s in self.secrets]
        if len(set(slots)) != len(slots):
            errs.append("secrets: duplicate slot names")
        for h in self.help_hosts:
            if not T.is_hostname(h):
                errs.append(f"help_hosts: {h!r} is not a host name")
        # transport vs source
        remote = self.source.kind == "remote"
        if remote and self.transport == "stdio":
            errs.append("remote sources use streamable-http (or legacy sse)")
        if self.transport == "sse" and not remote:
            errs.append("sse is accepted for remote sources only")
        if remote and (self.volumes or self.events or self.run.mode == "service"):
            errs.append("remote sources have no volumes, events or service mode")
        if any(s.inject == "file" for s in self.secrets) and remote:
            errs.append("file secrets need a runner, not a remote source")
        if self.events and self.run.mode != "service":
            errs.append("only service connectors may declare events (ARCH §4.7)")
        # templates reference declared names only
        texts: list[str] = [*self.entrypoint.args, *self.entrypoint.runtime_args,
                            *self.entrypoint.env.values(), *self.entrypoint.headers.values(),
                            *([self.entrypoint.url] if self.entrypoint.url else [])]
        if isinstance(self.source, RemoteSource):
            texts += [self.source.url, *self.source.headers.values()]
        texts += self.network.hosts
        for t in texts:
            for kind, name in T.template_refs(t):
                if kind == "config" and name not in cfg:
                    errs.append(f"template {{config.{name}}} has no config property")
                elif kind == "secret" and name not in slots:
                    errs.append(f"template {{secret.{name}}} has no secret slot")
                elif kind not in ("config", "secret"):
                    errs.append(f"template {{{kind}.{name}}}: only config/secret refs")
        # auth alternatives
        for alt in self.auth:
            for k in alt.when or {}:
                if k.removeprefix("config.") not in cfg:
                    errs.append(f"auth.when {k}: no such config property")
            if alt.oauth and alt.oauth.token_slot and alt.oauth.token_slot not in slots:
                errs.append(f"auth.oauth.token_slot {alt.oauth.token_slot!r} not declared")
        # reserved names never get hints or effects
        for tool in self.tool_hints:
            if is_reserved_tool(tool):
                errs.append(f"tool_hints: {tool} is reserved")
        for eff in ("read", "write", "send"):
            for g in getattr(self.effects, eff):
                if g.startswith("__"):
                    errs.append(f"effects.{eff}: {g} targets reserved tools")
        evs = [e.type for e in self.events]
        if len(set(evs)) != len(evs):
            errs.append("events: duplicate types")
        vols = [v.name for v in self.volumes]
        if len(set(vols)) != len(vols):
            errs.append("volumes: duplicate names")
        if self.requires_core is not None:
            try:
                SpecifierSet(self.requires_core)
            except InvalidSpecifier:
                errs.append(f"requires_core {self.requires_core!r} is not a version specifier")
        if self.registry_name is not None and "/" not in self.registry_name:
            errs.append("registry_name must look like <namespace>/<name>")
        if errs:
            raise ValueError("; ".join(errs))
        return self

    def _reviewer_texts(self) -> list[tuple[str, str]]:
        """Every string a reviewer or the model reads as text (hidden-character check)."""
        out = [("title", self.title), ("description", self.description)]
        if self.publisher is not None:
            out.append(("publisher.name", self.publisher.name))
        if self.account_kind is not None:
            out.append(("account_kind", self.account_kind))
        for sl in self.secrets:
            out.append((f"secrets.{sl.name}.label", sl.label))
            if sl.description:
                out.append((f"secrets.{sl.name}.description", sl.description))
            if sl.prefix:
                out.append((f"secrets.{sl.name}.prefix", sl.prefix))
        for tool, h in self.tool_hints.items():
            out.append(("tool_hints key", tool))
            out += [(f"tool_hints.{tool}.tags", t) for t in (*h.tags_en, *h.tags_ru)]
        for eff in ("read", "write", "send"):
            out += [(f"effects.{eff}", g) for g in getattr(self.effects, eff)]
        out += [("events.type", e.type) for e in self.events]
        return out

    # ---- helpers used by core
    def to_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)

    @property
    def hash(self) -> str:
        return manifest_hash(self)

    def config_defaults(self) -> dict[str, Any]:
        props = self.config.get("properties", {})
        return {k: p["default"] for k, p in props.items() if "default" in p}

    def select_auth(self, config: Mapping[str, Any]) -> AuthAlternative:
        """First alternative whose ``when`` matches ``config`` (ARCH §4.6)."""
        for alt in self.auth:
            ok = True
            for k, want in (alt.when or {}).items():
                have = config.get(k.removeprefix("config."))
                ok &= have in want if isinstance(want, list) else have == want
            if ok:
                return alt
        raise ManifestRejected("no auth alternative matches this config")


def manifest_hash(m: Manifest) -> str:
    raw = json.dumps(m.to_json(), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


# ------------------------------------------------------------------ parsing

_KEY_TOKENS = re.compile(r"[-_.:]+")


def is_trust_key(key: object) -> bool:
    """A key that claims trust: a trust word itself, or a vendor extension (``x-...``,
    ``_...``) any of whose words, or adjacent word pairs, is one (``x-selfmcp-trust``,
    ``x_first_party``)."""
    if not isinstance(key, str):
        return False
    k = key.lower()
    if k in TRUST_KEYS:
        return True
    if not k.startswith(("x-", "x_", "_")):
        return False
    words = [w for w in _KEY_TOKENS.split(k) if w]
    pairs = [a + b for a, b in itertools.pairwise(words)]
    return any(w in TRUST_KEYS for w in words + pairs)


def _trust_claims(data: Mapping[str, Any]) -> list[str]:
    """Trust-looking keys at the top level or in the sections that describe the package.
    Config/event schemas, tool hints and provenance hold data whose keys are free names."""
    found = [k for k in data if is_trust_key(k)]
    for sec in ("publisher", "source", "run", "network", "entrypoint"):
        sub = data.get(sec)
        if isinstance(sub, Mapping):
            found += [f"{sec}.{k}" for k in sub if is_trust_key(k)]
    return [str(k) for k in found]


MAX_MANIFEST_BYTES = 256 * 1024


def _load(raw: str | bytes | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(raw, Mapping):
        return raw
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestInvalid([f"manifest larger than {MAX_MANIFEST_BYTES} bytes"])
    try:
        # Anchors/aliases are refused: they can expand into huge documents.
        if any(isinstance(ev, yaml.AliasEvent) for ev in yaml.parse(raw, Loader=yaml.SafeLoader)):
            raise ManifestInvalid(["YAML aliases are not allowed in manifests"])
        data = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        raise ManifestInvalid([f"not valid YAML/JSON: {e}"]) from None
    if not isinstance(data, Mapping):
        raise ManifestInvalid(["manifest must be a mapping"])
    return data


def parse_manifest(raw: str | bytes | Mapping[str, Any]) -> Manifest:
    """Validate a manifest (YAML/JSON text or a mapping). Raises ``ManifestInvalid``."""
    data = _load(raw)
    claims = _trust_claims(data)
    if claims:
        raise ManifestInvalid(
            [f"manifests may not declare trust ({', '.join(claims)}); trust is derived "
             "from the source (ARCH §4.4a)"], trust_claim=True)
    if data.get("schema") != SCHEMA_ID:
        raise ManifestInvalid([f"schema must be {SCHEMA_ID}"])
    try:
        return Manifest.model_validate(data)
    except ValidationError as e:
        errs = [f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
                for err in e.errors(include_url=False)]
        raise ManifestInvalid(errs) from None


def json_schema() -> dict[str, Any]:
    """JSON Schema of the manifest, exported to ``docs/schemas/connector.v1.json``."""
    s = Manifest.model_json_schema(by_alias=True, mode="validation")
    s["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    s["$id"] = "https://selfmcp.invalid/schemas/connector.v1.json"
    s["title"] = "SelfMCP connector manifest (selfmcp.connector/v1)"
    s["description"] = ("Trust is never part of a manifest: it is derived from the source. "
                        "Cross-field rules (templates, config subset, egress) are checked by "
                        "selfmcp_core.connectors.parse_manifest.")
    return s

