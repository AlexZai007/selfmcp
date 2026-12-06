"""``InstallState``: the resumable installer state (ARCH §13.3, PLAN M5 "Interfaces").

One versioned pydantic model with two copies: the local one at
``~/.selfmcp/install-state.json`` (owner-only) and the server one at
``/opt/selfmcp/install-state.json``, which is the source of truth on resume (O14). The
server copy is ``server_copy()``: it leaves out local paths.

The state never holds a secret: no SSH password, owner password, recovery phrase, token or
key. A string that looks like one is refused on validation, so a phase that tries to
"remember" a secret fails in tests instead of writing it to disk. Secrets typed in the
wizard live only in memory until they reach the vault (§13.2).

The model is frozen: a phase returns a new state (``model_copy(update=...)`` or the helpers
below), so a failed phase never leaves a half-written state behind.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from selfmcp_core.connectors.secretscan import secret_value_reason
from selfmcp_installer.contracts.types import (
    LOCAL_SKIPS,
    ON_SERVER_SKIPS,
    PHASE_ORDER,
    ClientId,
    InstallMode,
    OsName,
    PhaseId,
)

SCHEMA_VERSION: Literal[1] = 1
STATE_SCHEMA: Literal["selfmcp.install-state"] = "selfmcp.install-state"
LOCAL_STATE_PATH = "~/.selfmcp/install-state.json"
SERVER_STATE_PATH = "/opt/selfmcp/install-state.json"

PhaseStatus = Literal["pending", "running", "needs_user", "done", "skipped", "failed"]
FINISHED: frozenset[PhaseStatus] = frozenset({"done", "skipped"})
BackupKind = Literal["s3", "b2", "r2", "sftp", "none"]
CleanupChoice = Literal["keep", "trash", "memory"]  # memory: instructions rewritten

_MAX_TEXT = 2000
# Free text a phase may store (NEEDS_USER instructions, failure reasons): plain, one line.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Fields whose values are random by nature but public (ids, hashes, key fingerprints).
_NOT_SECRET_KEYS = frozenset({"install_id", "device_id", "manifest_sha256",
                              "host_fingerprint", "created_at", "updated_at", "started_at",
                              "finished_at"})


class StateError(ValueError):
    """The state file cannot be used (corrupt, wrong schema, newer than this installer)."""


class StateTooNew(StateError):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PhaseRecord(_M):
    status: PhaseStatus = "pending"
    attempts: int = Field(0, ge=0)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # NEEDS_USER: the plain instruction relayed verbatim by the agent; failed: the reason.
    message: str | None = Field(None, max_length=_MAX_TEXT)
    # Small facts a phase keeps for resume (counts, ids, hashes). Values are scalars.
    detail: dict[str, str | int | bool | None] = Field(default_factory=dict)

    @field_validator("message")
    @classmethod
    def _plain(cls, v: str | None) -> str | None:
        if v is not None and _CONTROL.search(v):
            raise ValueError("message must be plain text without control characters")
        return v


class Target(_M):
    """Where SelfMCP runs. Cloud: a VPS over SSH; local: Docker on this computer.
    ``on_server``: a cloud install the installer runs on that server itself
    (``start --here``, ADR 0107): ``host`` is 127.0.0.1 (its own sshd) and ``public_ip``
    the address clients and the ACME CA reach."""

    mode: InstallMode = "cloud"
    host: str | None = None  # IP or host name the user gave (cloud)
    ssh_port: int = Field(22, ge=1, le=65535)
    ssh_user: str = "root"
    admin_user: str = "selfmcp"
    host_fingerprint: str | None = None  # TOFU (S20), shown in the wizard
    local_port: int | None = Field(None, ge=1, le=65535)  # local mode
    canonical_url: str | None = None  # https://<host>/mcp after the hostname/TLS chain
    on_server: bool = False  # the installer runs on the server itself (ADR 0107)
    public_ip: str | None = None  # on_server: the server's public address

    @field_validator("public_ip")
    @classmethod
    def _ip(cls, v: str | None) -> str | None:
        if v is not None:
            ipaddress.ip_address(v)  # ValueError -> validation error
        return v

    @model_validator(mode="after")
    def _mode(self) -> Target:
        if self.mode == "cloud" and not self.host:
            raise ValueError("cloud mode needs a host")
        if self.on_server and (self.mode != "cloud" or not self.public_ip):
            raise ValueError("an install on the server itself is a cloud install with a "
                             "public IP")
        return self


class OwnerChoices(_M):
    """Phase 5 choices. Never the password, phrase or TOTP seed themselves."""

    password_set: bool = False
    password_kind: Literal["simple", "advanced"] | None = None
    passkeys: int = Field(0, ge=0)
    totp: bool = False
    recovery_retyped: bool = False
    statistics: bool | None = None
    backup: BackupKind | None = None  # "none" = the explicit "no backups" tick (O27)


class ScanSummary(_M):
    os: OsName
    findings_file: str  # name inside ~/.selfmcp/, JSON lines of ``Finding.public()``
    counts: dict[str, int] = Field(default_factory=dict)  # per ``FindingKind``
    permission_denied: int = 0
    finished_at: datetime | None = None


class FilterSummary(_M):
    detections: int = 0
    confirmed: int = 0
    report_only: int = 0
    images_review: int = 0
    redaction_map_ref: str | None = None  # vault item title, e.g. "migration/redaction-map"


class UploadSummary(_M):
    manifest_sha256: str | None = None  # SHA-256 over the per-file manifest (phase 9)
    files: int = 0
    connector_drafts: int = 0
    vault_items: int = 0
    device_id: UUID | None = None  # device registered with the scanned facts (phase 8)
    device_name: str | None = None


class ClientRewrite(_M):
    """Phase 10 per client; the order is add → login → verify → remove (§13.8)."""

    client: ClientId
    config_path: str  # local; the first config file; dropped from the server copy
    # every config file of this client, first = ``config_path`` (Claude Desktop on
    # Windows has a classic and an MSIX one); local, dropped from the server copy
    config_paths: tuple[str, ...] = ()
    backup_dir: str | None = None  # ~/.selfmcp/backups/<ts>/ (redacted)
    self_added: bool = False
    login_done: bool = False
    verified: bool = False  # a real ``status`` call answered through this client
    removed: tuple[str, ...] = ()  # migrated entry names removed after verification
    kept: tuple[str, ...] = ()  # local-only and unsupported entries left in place
    helper_hook: bool = False

    @model_validator(mode="before")
    @classmethod
    def _paths(cls, data: Any) -> Any:
        """``config_path`` and ``config_paths`` agree: older records carry only the
        first; a record built from the list gets its first entry as ``config_path``."""
        if not isinstance(data, Mapping):
            return data
        d = dict(data)
        paths = tuple(str(p) for p in d.get("config_paths") or () if p)
        first = str(d.get("config_path") or "")
        if not paths and first:
            paths = (first,)
        elif paths and not first:
            first = paths[0]
        elif paths and first and paths[0] != first:
            paths = (first, *[p for p in paths if p != first])
        d["config_path"], d["config_paths"] = first, paths
        return d

    @model_validator(mode="after")
    def _order(self) -> ClientRewrite:
        if self.login_done and not self.self_added:
            raise ValueError("login before self was added")
        if self.verified and not self.login_done:
            raise ValueError("verified before login")
        if self.removed and not self.verified:
            raise ValueError("entries removed before the client was verified")
        return self


class CleanupGroup(_M):
    """Phase 11 per group; default Keep (§13.7)."""

    group: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")
    items: int = Field(0, ge=0)
    bytes: int = Field(0, ge=0)
    enabled: bool = False  # all gates held: hash + backup (or duplicate entry) + client
    choice: CleanupChoice = "keep"
    moved: int = Field(0, ge=0)  # moved to the OS Trash (``~/.selfmcp/trash-log.jsonl``)

    @model_validator(mode="after")
    def _gated(self) -> CleanupGroup:
        if self.choice == "trash" and not self.enabled:
            raise ValueError("cleanup chosen while its gates do not hold")
        if self.moved > self.items:
            raise ValueError("moved more items than the group has")
        return self


def _default_phases() -> dict[PhaseId, PhaseRecord]:
    return {p: PhaseRecord() for p in PHASE_ORDER}


class InstallState(_M):
    schema_: Literal["selfmcp.install-state"] = Field(STATE_SCHEMA, alias="schema")
    version: Literal[1] = SCHEMA_VERSION
    install_id: UUID = Field(default_factory=uuid4)
    installer_version: str
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)
    os: OsName
    target: Target
    phases: dict[PhaseId, PhaseRecord] = Field(default_factory=_default_phases)
    owner: OwnerChoices = Field(default_factory=OwnerChoices)
    scan: ScanSummary | None = None
    filter: FilterSummary | None = None
    upload: UploadSummary | None = None
    clients: tuple[ClientRewrite, ...] = ()
    cleanup: tuple[CleanupGroup, ...] = ()

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator("phases")
    @classmethod
    def _all_phases(cls, v: dict[PhaseId, PhaseRecord]) -> dict[PhaseId, PhaseRecord]:
        missing = [p for p in PHASE_ORDER if p not in v]
        if missing:
            raise ValueError(f"phases missing: {missing}")
        return {p: v[p] for p in PHASE_ORDER}

    @model_validator(mode="after")
    def _no_secrets(self) -> InstallState:
        for where, value in _strings(self.model_dump(mode="json", by_alias=True)):
            if where.rsplit(".", 1)[-1] in _NOT_SECRET_KEYS:
                continue
            if _looks_secret(value):
                raise ValueError(f"{where}: install state must not hold a secret")
        return self

    # ---------------------------------------------------------------- queries

    def current(self) -> PhaseId | None:
        """The first phase that is not finished, or ``None`` when the install is done."""
        for p in PHASE_ORDER:
            if self.phases[p].status not in FINISHED:
                return p
        return None

    @property
    def done(self) -> bool:
        return self.current() is None

    def skipped_for_mode(self) -> frozenset[PhaseId]:
        if self.target.mode == "local":
            return LOCAL_SKIPS
        return ON_SERVER_SKIPS if self.target.on_server else frozenset()

    # ---------------------------------------------------------------- updates

    def with_phase(self, phase: PhaseId, **changes: Any) -> InstallState:
        rec = self.phases[phase].model_copy(update=changes)
        PhaseRecord.model_validate(rec.model_dump())  # re-run validators on the copy
        return self.touch(phases={**self.phases, phase: rec})

    def touch(self, **update: Any) -> InstallState:
        """Copy with ``update`` applied, ``updated_at`` bumped and every validator re-run."""
        data = self.model_dump(by_alias=True)
        data.update(update)
        data["updated_at"] = _now()
        return InstallState.model_validate(data)

    # ---------------------------------------------------------------- copies

    def server_copy(self) -> dict[str, Any]:
        """What goes to ``/opt/selfmcp/install-state.json``: no local paths."""
        data = self.model_dump(mode="json", by_alias=True)
        data["clients"] = [{k: v for k, v in c.items() if k not in ("config_path",
                                                                     "config_paths",
                                                                     "backup_dir")}
                           for c in data["clients"]]
        if data.get("scan"):
            data["scan"].pop("findings_file", None)
        return data


_SPLIT = re.compile(r"[\s,;'\"()<>\[\]{}]+")


def _looks_secret(value: str) -> bool:
    """The value or any word of it carries a secret marker (known prefix, bearer, URL
    credential, JWT, PEM, ...): a token inside a sentence counts. Entropy alone does not,
    as in the filter (O20): local paths and file names would trip it."""
    for w in (value, *_SPLIT.split(value)):
        reason = secret_value_reason(w) if len(w) >= 8 else None
        if reason is not None and reason != "high-entropy string":
            return True
    return False


def _strings(value: Any, where: str = "") -> list[tuple[str, str]]:
    if isinstance(value, str):
        return [(where, value)]
    if isinstance(value, Mapping):
        return [s for k, v in value.items() for s in _strings(v, f"{where}.{k}")]
    if isinstance(value, list | tuple):
        return [s for i, v in enumerate(value) for s in _strings(v, f"{where}[{i}]")]
    return []


# ------------------------------------------------------------------ files

# version -> function that turns that version's JSON into the next version's JSON.
MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {}


def dump_state(state: InstallState) -> bytes:
    return (json.dumps(state.model_dump(mode="json", by_alias=True), indent=2,
                       ensure_ascii=False) + "\n").encode("utf-8")


def load_state(raw: bytes | str | Mapping[str, Any]) -> InstallState:
    """Parse a local or server copy, upgrading older versions through ``MIGRATIONS``.

    A server copy lacks local paths; ``merge_server_copy`` puts them back on resume.
    """
    try:
        data: Any = dict(raw) if isinstance(raw, Mapping) else json.loads(raw)
    except ValueError as e:
        raise StateError(f"install state is not valid JSON: {e}") from None
    if not isinstance(data, dict) or data.get("schema") != STATE_SCHEMA:
        raise StateError("not an install state file")
    version = data.get("version")
    if not isinstance(version, int) or version < 1:
        raise StateError("install state has no valid version")
    if version > SCHEMA_VERSION:
        raise StateTooNew(f"install state version {version} is newer than this installer "
                          f"({SCHEMA_VERSION}); run the newer installer")
    while version < SCHEMA_VERSION:
        data = MIGRATIONS[version](data)
        version += 1
        data["version"] = version
    try:
        return InstallState.model_validate(data)
    except ValueError as e:
        raise StateError(f"install state is invalid: {e}") from None


def merge_server_copy(server: Mapping[str, Any], local: InstallState | None) -> InstallState:
    """Resume rule (O14): the server copy wins for everything it carries; local paths of
    clients come from the local copy when the install ids match."""
    data = dict(server)
    if local is not None and str(local.install_id) == str(data.get("install_id")):
        paths = {c.client: c for c in local.clients}
        data["clients"] = [
            {**c, "config_path": paths[c["client"]].config_path,
             "config_paths": paths[c["client"]].config_paths,
             "backup_dir": paths[c["client"]].backup_dir}
            if c.get("client") in paths else {**c, "config_path": "", "config_paths": ()}
            for c in data.get("clients", [])]
        if data.get("scan") and local.scan is not None:
            data["scan"] = {**data["scan"], "findings_file": local.scan.findings_file}
    else:
        data["clients"] = [{**c, "config_path": "", "config_paths": ()}
                           for c in data.get("clients", [])]
        if data.get("scan"):
            data["scan"] = {**data["scan"], "findings_file": ""}
    return load_state(data)
