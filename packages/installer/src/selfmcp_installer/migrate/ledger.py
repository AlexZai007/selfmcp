"""``~/.selfmcp/migration.json``: what the migration already did, for resume and rollback.

Holds references only (vault item refs, draft ids, device id, item keys): never a secret
value. Written owner-only after every server call, so a retried phase skips what the
server already has instead of creating a second vault item or draft.

A vault title counts as stored only for the value it was stored with: ``vault_fps`` keeps
an HMAC of that value under a random per-install key (local file only, never sent). If a
config value changed between two runs, the new value is stored as a new vault item, and a
backup never points at a ref that holds another value.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from selfmcp_installer.clients.system import CommandRunner, write_private_file
from selfmcp_installer.contracts.types import OsName

LEDGER_NAME = "migration.json"
LEDGER_SCHEMA = "selfmcp.migration-ledger/v1"
# connect answers whose values reached the vault (the client entry may then be removed)
LANDED = frozenset({"connected", "installed", "setup", "review", "failed"})


@dataclass
class Ledger:
    path: Path
    install_id: str
    vault_refs: dict[str, str] = field(default_factory=dict)  # vault title -> ref
    drafts: dict[str, str] = field(default_factory=dict)  # planned draft id -> server id
    device_id: str | None = None
    device_name: str | None = None
    helper_connection: str | None = None
    plan: Mapping[str, Any] = field(default_factory=dict)  # MigrationPlan.public()
    vault_fps: dict[str, str] = field(default_factory=dict)  # vault title -> value HMAC
    fp_key: str = field(default_factory=lambda: secrets.token_hex(16), repr=False)
    # ADR 0103: planned draft id -> what the server's connect answered (status, ns, link,
    # message, ``fp`` = HMAC of the entry sent); no values
    connected: dict[str, dict[str, str]] = field(default_factory=dict)

    def not_moved(self) -> set[str]:
        """Draft ids the server could not take: their entries stay in the clients."""
        return {d for d, r in self.connected.items() if r.get("status") not in LANDED}

    def fingerprint(self, value: str) -> str:
        return hmac.new(self.fp_key.encode("ascii"), value.encode("utf-8"),
                        hashlib.sha256).hexdigest()[:32]

    def holds(self, title: str, value: str) -> bool:
        """``title`` was stored in the vault with exactly this ``value``."""
        fp = self.vault_fps.get(title)
        return title in self.vault_refs and fp is not None \
            and hmac.compare_digest(fp, self.fingerprint(value))

    def stored(self, title: str, value: str, ref: str) -> None:
        self.vault_refs[title] = ref
        self.vault_fps[title] = self.fingerprint(value)

    @classmethod
    def load(cls, path: Path, install_id: str) -> Ledger:
        if not path.is_file():
            return cls(path, install_id)
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("schema") != LEDGER_SCHEMA or data.get("install_id") != install_id:
            return cls(path, install_id)  # another install: start fresh, never merge
        led = cls(path, install_id, dict(data.get("vault_refs", {})),
                  dict(data.get("drafts", {})), data.get("device_id"),
                  data.get("device_name"), data.get("helper_connection"),
                  dict(data.get("plan", {})), dict(data.get("vault_fps", {})))
        conn = data.get("connected")
        if isinstance(conn, dict):
            led.connected = {str(k): {str(a): str(b) for a, b in v.items()}
                             for k, v in conn.items() if isinstance(v, dict)}
        if isinstance(data.get("fp_key"), str) and data["fp_key"]:
            led.fp_key = data["fp_key"]
        else:
            led.vault_fps = {}  # no key: no fingerprint can be trusted
        return led

    def save(self, os_name: OsName, runner: CommandRunner) -> None:
        data = {"schema": LEDGER_SCHEMA, "install_id": self.install_id,
                "vault_refs": self.vault_refs, "drafts": self.drafts,
                "device_id": self.device_id, "device_name": self.device_name,
                "helper_connection": self.helper_connection, "plan": dict(self.plan),
                "vault_fps": self.vault_fps, "fp_key": self.fp_key,
                "connected": self.connected}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_private_file(self.path, json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                           os_name, runner)
