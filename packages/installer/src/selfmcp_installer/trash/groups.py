"""Cleanup groups (ARCH §13.7): which local files may be offered for the OS Trash.

Only files the upload sent and the server confirmed are candidates. The upload writes one
``UploadedFile`` per file (``~/.selfmcp/upload-manifest.jsonl``): the local file's SHA-256
when it was read, the SHA-256 of what was sent (after redaction) and the server manifest's
SHA-256 for it. A file is ``intact`` when the server copy equals what was sent and the
local file has not changed since; anything else stays.

Never offered, whatever the manifest says: hard excludes (transcripts, Codex sessions,
``~/.selfmcp``), project ``.mcp.json`` files (O22), client configs (their entries are
handled by the client rewrite), anything outside the known content folders, and any file
whose real path (links resolved) leaves the real path of its content root: a symlinked
skill folder is uploaded (marked ``upload_only``) but its files are never offered.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from selfmcp_installer.contracts.types import OsName
from selfmcp_installer.paths.content import NEVER_NAMES, contained
from selfmcp_installer.paths.tables import excluded_by, sync_root_of

GroupKind = Literal["files", "config_entries"]


@dataclass(frozen=True)
class UploadedFile:
    local_path: Path
    server_path: str
    local_sha256: str  # local bytes when read for upload
    sent_sha256: str  # bytes sent (after redaction)
    server_sha256: str | None  # server manifest (phase 9); None = not confirmed
    upload_only: bool = False  # the scan found it behind a link out of its root

    @classmethod
    def from_json(cls, d: Mapping[str, object]) -> UploadedFile:
        return cls(Path(str(d["local_path"])), str(d["server_path"]),
                   str(d["local_sha256"]), str(d["sent_sha256"]),
                   None if d.get("server_sha256") is None else str(d["server_sha256"]),
                   bool(d.get("upload_only", False)))


def load_upload_manifest(path: Path) -> list[UploadedFile]:
    if not path.is_file():
        return []
    return [UploadedFile.from_json(json.loads(line))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True)
class GroupItem:
    path: Path
    bytes: int
    sha256: str  # local SHA-256 at upload time; checked again right before the move
    intact: bool  # server copy == sent and local unchanged
    reason: str | None = None
    root: Path | None = None  # content root the item was grouped under (mover rechecks)


@dataclass(frozen=True)
class GroupPlan:
    group: str  # matches ``CleanupGroup.group``
    title: str
    kind: GroupKind = "files"
    items: tuple[GroupItem, ...] = ()
    sync: frozenset[str] = field(default_factory=frozenset)  # icloud / onedrive

    @property
    def bytes(self) -> int:
        return sum(i.bytes for i in self.items)

    @property
    def intact(self) -> bool:
        return bool(self.items) and all(i.intact for i in self.items)


def group_of(path: Path, os_name: OsName, env: Mapping[str, str],
             vaults: Mapping[str, Path]) -> tuple[str, str] | None:
    """``(group id, title)`` for a content file, ``None`` if it is never offered: a config
    name, a hard exclude, or a path whose real file (after every link) is not under the
    real path of its content root (``paths.content.contained``)."""
    g = _root_of(path, os_name, env, vaults)
    return None if g is None else (g[0], g[1])


def _root_of(path: Path, os_name: OsName, env: Mapping[str, str],
             vaults: Mapping[str, Path]) -> tuple[str, str, Path] | None:
    if path.name.lower() in NEVER_NAMES or excluded_by(path, os_name, env) is not None:
        return None
    return contained(path, os_name, env, vaults)


def build_groups(uploaded: Iterable[UploadedFile], os_name: OsName,
                 env: Mapping[str, str], vaults: Mapping[str, Path]) -> list[GroupPlan]:
    items: dict[str, list[GroupItem]] = {}
    titles: dict[str, str] = {}
    sync: dict[str, set[str]] = {}
    for u in uploaded:
        if u.upload_only:
            continue  # content the scan found behind a link: uploaded, never trashed
        g = _root_of(u.local_path, os_name, env, vaults)
        if g is None or not u.local_path.is_file():
            continue
        gid, title, root = g
        titles[gid] = title
        reason = None
        if u.server_sha256 is None or u.server_sha256 != u.sent_sha256:
            reason = "the server copy does not match what was uploaded"
        elif sha256_file(u.local_path) != u.local_sha256:
            reason = "changed since the upload"
        items.setdefault(gid, []).append(GroupItem(
            u.local_path, u.local_path.stat().st_size, u.local_sha256, reason is None,
            reason, root))
        kind = sync_root_of(u.local_path, os_name, env)
        if kind:
            sync.setdefault(gid, set()).add(kind)
    return [GroupPlan(gid, titles[gid], "files", tuple(sorted(v, key=lambda i: str(i.path))),
                      frozenset(sync.get(gid, set())))
            for gid, v in sorted(items.items())]

