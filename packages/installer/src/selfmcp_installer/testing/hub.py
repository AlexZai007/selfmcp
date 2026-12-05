"""In-memory installer server for tests and the e2e (ADR 0065, ADR 0067).

``FakeHub`` is the ``HubApi`` side (devices, tokens, vault, drafts, connections);
``FakeInstallerHub`` adds the content side (``ContentApi``). Both refuse every call
without an owner session from ``login()``. Token values are built at runtime."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import SecretStr

from selfmcp_core.contracts.devices import DEVICE_FACTS_SCOPES, safe_fact_value
from selfmcp_installer.contracts.types import ClientId
from selfmcp_installer.device.hub import (
    ConnectionInfo,
    FactValues,
    HubError,
    IssuedToken,
    OwnerSession,
    RegisteredDevice,
    TokenPurpose,
)
from selfmcp_installer.upload.api import BackupStatus


def owner_session() -> OwnerSession:
    return OwnerSession(session_id=str(uuid4()), authenticated_at=datetime.now(UTC),
                        factor="passkey", cookie=SecretStr("c" + secrets.token_hex(8)))


def fake_token() -> str:
    return "smcp" + "_" + secrets.token_urlsafe(24)


FAMILY = {"claude_code": "claude-code", "codex": "codex", "cursor": "other",
          "claude_desktop": "claude-web", "opencode": "other"}


@dataclass
class FakeHub:
    """In-memory server: refuses calls without a known owner session; a token-issuing
    call is the only way to get a token; records everything for assertions."""

    sessions: set[str] = field(default_factory=set)
    devices: dict[UUID, dict[str, Any]] = field(default_factory=dict)
    vault: dict[str, str] = field(default_factory=dict, repr=False)
    kinds: dict[str, str] = field(default_factory=dict)  # vault ref -> personal|connector
    drafts: dict[str, dict[str, Any]] = field(default_factory=dict)
    # device id -> fact name -> entry without values (ADR 0085)
    local_entries: dict[UUID, dict[str, Any]] = field(default_factory=dict)
    tokens: list[IssuedToken] = field(default_factory=list, repr=False)
    conns: list[ConnectionInfo] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    token_clients: dict[UUID, str] = field(default_factory=dict)  # local-mode conn -> client
    fail: set[str] = field(default_factory=set)
    scope_override: frozenset[str] | None = None
    device_override: UUID | None = None

    def login(self) -> OwnerSession:
        s = owner_session()
        self.sessions.add(s.session_id)
        return s

    def _owner(self, owner: OwnerSession, op: str) -> None:
        self.calls.append(op)
        if op in self.fail:
            raise HubError(f"{op} refused by the fake")
        if not isinstance(owner, OwnerSession) or owner.session_id not in self.sessions:
            raise HubError("owner session required")

    async def register_device(self, owner: OwnerSession, *, name: str, os: str,
                              facts: FactValues) -> RegisteredDevice:
        self._owner(owner, "register_device")
        accepted: dict[str, Any] = {}
        dropped = 0
        for k, vals in facts.items():
            vs = [vals] if isinstance(vals, str) else list(vals)
            ok = [v for v in vs if safe_fact_value(v)]
            dropped += len(vs) - len(ok)
            if ok:
                accepted[k] = ok if not isinstance(vals, str) else ok[0]
        d = uuid4()
        self.devices[d] = {"name": name, "os": os, "facts": accepted, "source": "installer"}
        return RegisteredDevice(d, name, sum(len(v) if isinstance(v, list) else 1
                                             for v in accepted.values()), dropped)

    async def issue_token(self, owner: OwnerSession, *, device_id: UUID,
                          purpose: TokenPurpose, client: ClientId | None = None,
                          ttl_days: int = 365) -> IssuedToken:
        self._owner(owner, f"issue_token:{purpose}")
        if device_id not in self.devices:
            raise HubError("unknown device")
        scopes = {"helper": DEVICE_FACTS_SCOPES, "verify": frozenset({"mcp:read"}),
                  "local_client": frozenset({"mcp"})}[purpose]
        tok = IssuedToken(SecretStr(fake_token()), uuid4(),
                          self.device_override or device_id,
                          self.scope_override or scopes, purpose)
        self.tokens.append(tok)
        if purpose == "local_client" and client:
            self.token_clients[tok.connection_id] = client
            self.conns.append(ConnectionInfo(tok.connection_id, device_id, FAMILY[client],
                                             tok.scopes))
        return tok

    async def put_secret(self, owner: OwnerSession, *, title: str, value: SecretStr,
                         kind: str = "personal") -> str:
        self._owner(owner, "put_secret")
        self.kinds[f"vault:{len(self.vault) + 1}"] = kind
        ref = f"vault:{len(self.vault) + 1}"
        self.vault[ref] = value.get_secret_value()
        return ref

    async def connect_entry(self, owner: OwnerSession, *, entry: str,
                            files: Sequence[Mapping[str, str]] = (),
                            origin: str = "") -> dict[str, Any]:
        """The server's connect path (ADR 0103) in memory: the owner channel's inference
        finds the values, they go to the vault as connector items, and the MCP counts as
        installed under its entry name (recorded in ``drafts``, approved)."""
        from selfmcp_core.connectors.infer import infer

        self._owner(owner, "connect")
        inf = infer(entry, "owner").single
        if inf.outcome != "draft" or inf.draft is None:
            return {"status": "unsupported", "message": inf.reason or inf.outcome}
        refs = {}
        for slot, value in inf.owner_values.items():
            ref = f"vault:{len(self.vault) + 1}"
            self.vault[ref], self.kinds[ref] = value, "connector"
            refs[slot] = ref
        text = json.dumps(inf.public())
        for v in self.vault.values():
            if v in text:
                raise AssertionError("a draft holds a secret value")
        ns = str(inf.draft["id"])
        self.drafts[ns] = {"manifest": dict(inf.draft), "secret_refs": refs,
                           "origin": origin, "files": [dict(f) for f in files],
                           "installed": True}
        return {"status": "connected", "ns": ns, "link": f"/panel/mcp/{ns}"}

    async def read_secret(self, owner: OwnerSession, ref: str) -> SecretStr:
        self._owner(owner, "read_secret")
        return SecretStr(self.vault[ref])

    async def create_draft(self, owner: OwnerSession, *, manifest: Mapping[str, Any],
                           secret_refs: Mapping[str, str], origin: str) -> str:
        self._owner(owner, "create_draft")
        text = json.dumps(manifest)
        for v in self.vault.values():
            if v in text:
                raise AssertionError("a draft holds a secret value")
        did = f"draft-{len(self.drafts) + 1}"
        self.drafts[did] = {"manifest": dict(manifest), "secret_refs": dict(secret_refs),
                            "origin": origin}
        return did

    async def put_local_entries(self, owner: OwnerSession, *, device_id: UUID,
                                entries: Mapping[str, Any]) -> int:
        self._owner(owner, "put_local_entries")
        if device_id not in self.devices:
            raise HubError("unknown device")
        text = json.dumps(entries)
        for v in self.vault.values():
            if v in text:
                raise AssertionError("a local entry holds a secret value")
        self.local_entries[device_id] = dict(entries)
        return len(entries)

    async def connections(self, owner: OwnerSession) -> Sequence[ConnectionInfo]:
        self._owner(owner, "connections")
        return list(self.conns)

    def call(self, client: str, device_id: UUID | None, *, tool: str = "status",
             kind: str = "computer", via_token: bool = False,
             at: datetime | None = None, conn: UUID | None = None) -> UUID:
        """Simulate an AI client calling ``tool`` through its connection (``via_token``:
        the local-mode connection issued to that client; ``at``: the server's clock)."""
        when = at or datetime.now(UTC)
        if conn is not None:  # a call through an existing connection
            for i, c in enumerate(self.conns):
                if c.connection_id == conn:
                    self.conns[i] = ConnectionInfo(c.connection_id, c.device_id,
                                                   c.client_family, c.scopes, kind, when, tool)
                    return conn
            raise AssertionError("unknown connection")
        if via_token:
            for i, c in enumerate(self.conns):
                tok = next((t for t in self.tokens if t.connection_id == c.connection_id
                            and t.purpose == "local_client"), None)
                if tok is not None and self.token_clients.get(c.connection_id) == client \
                        and c.device_id == device_id:
                    self.conns[i] = ConnectionInfo(c.connection_id, c.device_id,
                                                   c.client_family, c.scopes, kind, when, tool)
                    return c.connection_id
            raise AssertionError(f"no local token for {client}")
        cid = uuid4()
        self.conns.append(ConnectionInfo(cid, device_id, FAMILY[client],
                                         frozenset({"mcp"}), kind, when, tool))
        return cid


@dataclass
class FakeInstallerHub(FakeHub):
    """``FakeHub`` + content upload, server manifest and backup status."""

    files: dict[str, bytes] = field(default_factory=dict, repr=False)
    documents: dict[str, bytes] = field(default_factory=dict, repr=False)
    backup: BackupStatus = field(default_factory=lambda: BackupStatus(None, None))
    corrupt: set[str] = field(default_factory=set)  # server paths stored altered

    async def put_file(self, owner: OwnerSession, *, server_path: str, data: bytes) -> str:
        self._owner(owner, "put_file")
        stored = data + b"\n" if server_path in self.corrupt else data
        self.files[server_path] = stored
        return hashlib.sha256(stored).hexdigest()

    async def put_document(self, owner: OwnerSession, *, title: str, filename: str,
                           data: bytes) -> str:
        self._owner(owner, "put_document")
        ref = f"vault:doc-{len(self.documents) + 1}"
        self.documents[ref] = data
        return ref

    async def manifest(self, owner: OwnerSession) -> Mapping[str, str]:
        self._owner(owner, "manifest")
        return {k: hashlib.sha256(v).hexdigest() for k, v in self.files.items()}

    async def backup_status(self, owner: OwnerSession) -> BackupStatus:
        self._owner(owner, "backup_status")
        return self.backup

    def verified_backup(self, target: str = "s3") -> None:
        self.backup = BackupStatus(target, datetime.now(UTC))
