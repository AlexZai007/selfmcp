"""Redacted config backups for ``rollback-clients`` (ARCH §13.7, §13.8).

Before a client config is touched, its MCP entries are saved to
``~/.selfmcp/backups/<ts>/<client>-<n>.json`` (owner-only folder). Secrets are never
written there: a value that moved to the vault becomes ``«moved to vault:<k>»`` with
``refs[<k>]`` = the vault reference, any other secret-shaped string becomes
``«redacted»`` (it is still in the live config, which is never deleted). Rollback puts
the vault values back from those references.

Next to it (ADR 0103) the installer keeps a **full copy**: ``<client>-<n>.full.json``
with the entries exactly as they were and ``<client>-<n>.orig`` with the config file's
bytes, both owner-only. They hold the same values the config itself held on this
computer; rollback uses them when a vault value cannot be read (the server keeps MCP
values bound to their MCP), and the owner can copy the original file back by hand.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from selfmcp_core.connectors.secretscan import is_secret, secret_value_reason
from selfmcp_installer.clients.configs import ConfigFile, read_entries
from selfmcp_installer.clients.system import CommandRunner, private_dir, write_private_file
from selfmcp_installer.contracts.types import OsName

BACKUP_SCHEMA = "selfmcp.client-backup/v1"
FULL_SCHEMA = "selfmcp.client-backup-full/v1"
REDACTED = "«redacted»"
# A vault value this short is a flag or a number ("1", "true"), not a credential: matching
# it as a substring would rewrite unrelated text ("us-central1") and trip the leak check on
# the schema name ("client-backup/v1"). Such values stay as they are, like in the config.
MIN_MATCH_LEN = 8
_VAULT = re.compile(r"«moved to vault:(\d+)»")


def vault_marker(k: int) -> str:
    return f"«moved to vault:{k}»"


@dataclass(frozen=True)
class Backup:
    path: Path
    client: str
    config_path: str
    entries: Mapping[str, Mapping[str, Any]]  # name -> redacted body (user-level only)
    refs: Mapping[str, str]  # marker number -> vault ref

    def body(self, name: str) -> Mapping[str, Any]:
        return self.entries[name]


def _redact(value: Any, key: str, known: list[tuple[str, str]],
            refs: dict[str, str]) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _redact(v, str(k), known, refs) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, key, known, refs) for v in value]
    if not isinstance(value, str):
        return value
    out = value
    for secret, ref in known:
        if secret and secret in out:
            k = next((n for n, r in refs.items() if r == ref), str(len(refs) + 1))
            refs[k] = ref
            out = out.replace(secret, vault_marker(int(k)))
    if out != value:
        return out
    bare = value.split("=", 1)[1] if value.startswith("-") and "=" in value else value
    if (is_secret(key, value) or secret_value_reason(bare) is not None) and value.strip():
        return REDACTED
    return value


def write_backup(folder: Path, n: int, cf: ConfigFile, vault_values: Mapping[str, str],
                 os_name: OsName, runner: CommandRunner) -> Backup:
    """``vault_values``: secret value -> vault ref, for values that moved to the vault."""
    private_dir(folder, os_name, runner)
    known = sorted(((v, r) for v, r in vault_values.items() if len(v) >= MIN_MATCH_LEN),
                   key=lambda kv: -len(kv[0]))
    refs: dict[str, str] = {}
    entries = {e.name: _redact(dict(e.body), e.name, known, refs)
               for e in read_entries(cf) if e.project is None}
    path = folder / f"{cf.client}-{n}.json"
    data = {"schema": BACKUP_SCHEMA, "client": cf.client, "config_path": str(cf.path),
            "source": cf.source, "format": cf.fmt,
            "saved_at": datetime.now(UTC).isoformat(), "entries": entries, "refs": refs}
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    for secret, _ in known:  # belt and braces: nothing secret reaches the disk
        if secret and secret in text:
            raise ValueError("backup would hold a secret value")
    write_private_file(path, text, os_name, runner)
    write_full_copy(path, cf, os_name, runner)
    return Backup(path, cf.client, str(cf.path), entries, refs)


def full_path(backup: Path) -> Path:
    return backup.with_name(backup.stem + ".full.json")


def write_full_copy(backup: Path, cf: ConfigFile, os_name: OsName,
                    runner: CommandRunner) -> None:
    """The config's user-level entries verbatim and the whole file as it was (0600)."""
    try:
        raw = cf.path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return
    entries = {e.name: dict(e.body) for e in read_entries(cf) if e.project is None}
    write_private_file(backup.with_name(backup.stem + ".orig"), raw, os_name, runner)
    write_private_file(full_path(backup), json.dumps(
        {"schema": FULL_SCHEMA, "config_path": str(cf.path), "entries": entries},
        indent=2, ensure_ascii=False) + "\n", os_name, runner)


def load_full(backup: Path) -> Mapping[str, Mapping[str, Any]]:
    """Entries of the full copy (empty when there is none)."""
    try:
        data = json.loads(full_path(backup).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("schema") != FULL_SCHEMA:
        return {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


def load_backup(path: Path) -> Backup:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != BACKUP_SCHEMA:
        raise ValueError(f"{path.name} is not a client backup")
    return Backup(path, data["client"], data["config_path"], data["entries"], data["refs"])


def backup_folder(selfmcp_dir: Path, now: datetime | None = None) -> Path:
    ts = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return selfmcp_dir / "backups" / ts


def markers(value: Any) -> set[str]:
    """Vault marker numbers inside a redacted body."""
    if isinstance(value, Mapping):
        return set().union(*(markers(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(markers(v) for v in value)) if value else set()
    return set(_VAULT.findall(value)) if isinstance(value, str) else set()


def fill(value: Any, values: Mapping[str, str]) -> Any:
    """Put vault values back (marker number -> value). ``«redacted»`` stays: the caller
    refuses to restore an entry that still holds it."""
    if isinstance(value, Mapping):
        return {k: fill(v, values) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, values) for v in value]
    if isinstance(value, str):
        return _VAULT.sub(lambda m: values[m.group(1)], value)
    return value


def has_redacted(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(has_redacted(v) for v in value.values())
    if isinstance(value, list):
        return any(has_redacted(v) for v in value)
    return isinstance(value, str) and REDACTED in value
