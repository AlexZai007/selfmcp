"""What one backup or restore run needs (ADR 0078), as the app prints it
(``selfmcp backup plan --json``) or the installer builds it from the owner's answers.

It travels on stdin only: it holds the target's credentials and the restic password,
which never appear on a command line or in a container's environment listing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from selfmcp_core.contracts.backups import (
    BACKUP_FIELDS,
    BACKUP_KINDS,
    RESTIC_PASSWORD_ENV,
    BackupTarget,
    TargetError,
)
from selfmcp_core.scrub import default_scrubber

PLAN_VERSION = 1
VOLUME_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
VOLUMES_FILE = "backup/volumes.json"  # inside the data dir and the snapshot
DUMP_FILE = "backup/db.dump"


class PlanError(ValueError):
    pass


@dataclass(frozen=True)
class VolumeRef:
    """A connector volume whose manifest says ``backup: true``."""

    instance: str
    name: str
    volume: str  # Docker volume name (orchestrator ``conn_volume``)
    size_mb: int = 100

    @property
    def rel(self) -> str:
        """Where the volume is mounted for the run, relative to the data dir."""
        return f"connectors/volumes/{self.instance}/{self.name}"

    def to_json(self) -> dict[str, Any]:
        return {"instance": self.instance, "name": self.name, "volume": self.volume,
                "size_mb": self.size_mb}

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> VolumeRef:
        try:
            v = cls(str(d["instance"]), str(d["name"]), str(d["volume"]),
                    int(d.get("size_mb", 100)))
        except (KeyError, TypeError, ValueError) as e:
            raise PlanError("bad volume entry") from e
        for part in (v.instance, v.name, v.volume):
            if not VOLUME_PART.match(part):
                raise PlanError(f"bad volume name {part[:40]!r}")
        return v


@dataclass(frozen=True)
class BackupPlan:
    target: BackupTarget
    secrets: Mapping[str, str] = field(repr=False)  # target secret fields
    restic_password: str = field(repr=False)
    files_opt_in: bool = False
    volumes: tuple[VolumeRef, ...] = ()
    app_version: str = "unknown"
    migration_head: str = "unknown"

    def env(self) -> dict[str, str]:
        """restic's own process environment: credentials and the repository password."""
        out = {RESTIC_PASSWORD_ENV: self.restic_password}
        for fld, var in self.target.env_names().items():
            # key ids are plain settings in the setup form, the keys are sealed secrets
            value = self.secrets.get(fld) or self.target.settings.get(fld)
            if value:
                out[var] = value
        return out

    def to_json(self) -> dict[str, Any]:
        return {"v": PLAN_VERSION, "target": {"kind": self.target.kind,
                                              "settings": dict(self.target.settings)},
                "secrets": dict(self.secrets), "restic_password": self.restic_password,
                "files_opt_in": self.files_opt_in,
                "volumes": [v.to_json() for v in self.volumes],
                "app_version": self.app_version, "migration_head": self.migration_head}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> BackupPlan:
        if not isinstance(data, Mapping) or data.get("v") != PLAN_VERSION:
            raise PlanError("not a backup plan of this version")
        t = data.get("target") or {}
        kind = t.get("kind")
        if kind not in BACKUP_KINDS or kind == "none":
            raise PlanError("no backup target is set")
        settings = {str(k): str(v) for k, v in dict(t.get("settings") or {}).items()}
        secrets = {str(k): str(v) for k, v in dict(data.get("secrets") or {}).items()}
        need_secret = BACKUP_FIELDS[kind][1]
        if missing := [k for k in need_secret if not secrets.get(k)]:
            raise PlanError("missing: " + ", ".join(missing))
        pw = data.get("restic_password")
        if not isinstance(pw, str) or len(pw) < 16:
            raise PlanError("the restic password is missing")
        target = BackupTarget(kind, settings)
        try:
            target.repository()
        except TargetError as e:
            raise PlanError(str(e)) from e
        for v in (pw, *secrets.values()):
            default_scrubber.add_secret(v)
        vols = tuple(VolumeRef.from_json(v) for v in data.get("volumes") or [])
        return cls(target, secrets, pw, bool(data.get("files_opt_in")), vols,
                   str(data.get("app_version") or "unknown"),
                   str(data.get("migration_head") or "unknown"))

    @classmethod
    def loads(cls, raw: bytes | str) -> BackupPlan:
        try:
            return cls.from_json(json.loads(raw))
        except json.JSONDecodeError as e:
            raise PlanError("the plan is not JSON") from e
