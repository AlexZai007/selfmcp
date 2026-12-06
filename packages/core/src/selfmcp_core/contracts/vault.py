"""vaultd: RPC schema and client contract (PLAN M3 Interfaces, ARCH §6, ADR 0040).

One source of truth for the daemon (``packages/vaultd``), its client and the fakes:
``RPC_METHODS`` says, per method, which peer roles may call it, whether the personal class
must be unlocked and which parameters exist. Policy is enforced in vaultd, never in callers.

Wire: JSON-RPC 2.0, one UTF-8 JSON object per line over the Unix socket
``/run/selfmcp/vault.sock``; a message is at most ``MAX_MESSAGE_BYTES``. The peer role comes
from ``SO_PEERCRED`` (uid -> role), never from the message. Errors are JSON-RPC errors with
``error.data.code`` = one of ``ERROR_CODES``; ``error.message`` never contains a secret.
Binary values travel as unpadded base64url strings.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from selfmcp_core.contracts.approvals import (
    ApprovalError,
    ApprovalMismatch,
    ApprovalRateLimited,
    ApprovalRejected,
    ApprovalTarget,
    ApprovalToken,
    ApprovalUsed,
    ChallengeExpired,
)
from selfmcp_core.contracts.secrets import (
    SecretError,
    SecretNotAllowed,
    SecretNotFound,
    VaultLocked,
)

SOCKET_PATH = "/run/selfmcp/vault.sock"
RPC_VERSION = 1
MAX_MESSAGE_BYTES = 2 * 1024 * 1024  # 1 MiB blob chunk as base64 + envelope
BLOB_CHUNK_BYTES = 1024 * 1024
MAX_BLOB_BYTES = 25 * 1024 * 1024

VaultRole = Literal["app", "worker", "orchestrator"]
ROLES: tuple[VaultRole, ...] = ("app", "worker", "orchestrator")
VaultState = Literal["uninitialized", "locked", "unlocked"]
ItemType = Literal["login", "token", "api_key", "card", "note", "document", "ssh_key", "totp"]
# personal = behind VK (master password); service = server-key class, survives locks and
# reboots (ADR 0002 Q1): every connector secret slot and secret output.
SecretClass = Literal["personal", "service"]
LockReason = Literal["manual", "lost_device", "inactivity", "max_lifetime", "restart",
                     "connection_revoked"]
SealPurpose = Literal["outbox", "event", "totp", "push", "oauth_state"]
Needs = Literal["none", "initialized", "unlocked", "by_class"]

DEFAULT_RELOCK_S = 7 * 24 * 3600  # REQ: 7 days of inactivity
MIN_RELOCK_S, MAX_RELOCK_S = 3600, 90 * 24 * 3600
DEFAULT_MAX_UNLOCK_S = 30 * 24 * 3600  # ADR 0002 Q2; 0 = off


# ------------------------------------------------------------------ errors

class VaultError(SecretError):
    code = "vault_error"


class VaultUnavailable(VaultError):
    """Socket missing, daemon down or reply malformed. Callers treat it like locked."""

    code = "vault_unavailable"


class VaultForbidden(VaultError):
    """This peer role may not call the method (e.g. ``worker`` -> ``decrypt_for_reveal``)."""

    code = "forbidden_role"


class VaultUninitialized(VaultError):
    code = "vault_uninitialized"


class VaultBadCredentials(VaultError):
    code = "bad_credentials"


class VaultRateLimited(VaultError):
    code = "rate_limited"


class VaultInvalidParams(VaultError):
    code = "invalid_params"


class VaultConflict(VaultError):
    """Already initialized, slot already bound, item version moved on."""

    code = "conflict"


# data.code -> (exception, JSON-RPC error.code). -32601/-32602 are the JSON-RPC standards.
ERROR_CODES: dict[str, tuple[type[Exception], int]] = {
    "vault_locked": (VaultLocked, -32001),
    "vault_uninitialized": (VaultUninitialized, -32002),
    "forbidden_role": (VaultForbidden, -32003),
    "secret_not_found": (SecretNotFound, -32004),
    "secret_not_allowed": (SecretNotAllowed, -32005),
    "bad_credentials": (VaultBadCredentials, -32006),
    "rate_limited": (VaultRateLimited, -32007),
    "conflict": (VaultConflict, -32008),
    "approval_rejected": (ApprovalRejected, -32010),
    "approval_used": (ApprovalUsed, -32011),
    "approval_mismatch": (ApprovalMismatch, -32012),
    "challenge_expired": (ChallengeExpired, -32013),
    "approval_rate_limited": (ApprovalRateLimited, -32014),
    "invalid_params": (VaultInvalidParams, -32602),
    "vault_error": (VaultError, -32000),
}


def error_from_wire(code: str, message: str = "") -> Exception:
    """The exception a client raises for ``error.data.code`` (unknown -> ``VaultError``)."""
    exc = ERROR_CODES.get(code, (VaultError, -32000))[0]
    return exc(message or code)


def error_code(exc: BaseException) -> str:
    """``error.data.code`` the daemon (or a fake) reports for ``exc``."""
    code = getattr(exc, "code", None)
    if isinstance(exc, SecretError | ApprovalError) and code in ERROR_CODES:
        return str(code)
    return "vault_error"


# ------------------------------------------------------------------ RPC schema

@dataclass(frozen=True)
class RpcMethod:
    name: str
    roles: frozenset[str]
    needs: Needs  # by_class: personal items need ``unlocked``, service items do not
    params: tuple[str, ...]  # names; "?" suffix = optional
    result: str
    secret_params: tuple[str, ...] = ()  # never logged, registered with the scrubber
    approval: str | None = None  # ApprovalAction the ``approval`` param must carry

    def allows(self, role: str) -> bool:
        return role in self.roles


def _m(name: str, roles: str, needs: Needs, params: str, result: str, *,
       hide: str = "", approval: str | None = None) -> RpcMethod:
    return RpcMethod(name, frozenset(roles.split()), needs, tuple(params.split()), result,
                     tuple(hide.split()), approval)


_ANY = "app worker orchestrator"
_METHODS: tuple[RpcMethod, ...] = (
    # ---- state
    _m("status", _ANY, "none", "", "VaultStatus"),
    _m("init", "app", "none", "password recovery?", "{recovery_phrase}",
       hide="password"),
    _m("unlock", "app", "initialized", "password? prf? credential_id? recovery_phrase?",
       "VaultStatus", hide="password prf recovery_phrase"),
    _m("lock", "app", "none", "reason", "VaultStatus"),
    # app only: activity is an owner tool call, never a background job (ARCH §6.3)
    _m("touch", "app", "none", "", "VaultStatus"),
    # a longer timer needs the password or a ``vault.policy`` approval (``policy_target``)
    # ``reveal_open`` (ADR 0096): reveals without a per-value approval while unlocked;
    # turning it on needs the password or a ``vault.policy`` approval for ``REVEAL_TARGET``
    _m("set_policy", "app", "unlocked",
       "relock_after_s? max_unlock_s? reveal_open? password? approval?",
       "VaultStatus", hide="password approval", approval="vault.policy"),
    _m("change_password", "app", "unlocked", "old new drop_wraps?", "{prf_passkeys,recovery}",
       hide="old new"),
    # a new recovery phrase replaces the old one, which stops opening the vault (ADR 0108)
    _m("rotate_recovery", "app", "initialized", "password", "{recovery_phrase}",
       hide="password"),
    # ---- owner factors pinned in vaultd (ARCH §6.4, §7.1)
    _m("passkey_pin", "app", "initialized",
       "credential_id public_key sign_count label password? approval?", "{pinned}",
       hide="password", approval="passkey.add"),
    _m("passkey_unpin", "app", "unlocked", "credential_id password? approval?", "{pinned}",
       hide="password approval", approval="passkey.remove"),
    _m("passkey_list", "app", "none", "", "{passkeys:[{credential_id,label,prf}]}"),
    _m("prf_enroll", "app", "unlocked", "credential_id prf password? approval?", "{}",
       hide="prf password approval", approval="passkey.prf"),
    _m("totp_set", "app", "unlocked", "secret code password? approval?", "{}",
       hide="secret code password approval", approval="totp.set"),
    # vaultd issues every approval nonce and remembers it until used or expired
    _m("approval_challenge", "app", "none", "action target", "{nonce,expires_at}"),
    _m("approval_verify", "app", "initialized", "approval", "{credential_id?,sign_count?}",
       hide="approval"),
    # ---- items
    _m("list_meta", _ANY, "none", "query? type? cls? upstream_id? trashed?",
       "{items:[VaultItemMeta]}"),
    _m("add_item", "app", "by_class", "type cls title fields tags? bound_upstreams?",
       "VaultItemMeta", hide="fields"),
    _m("update_item", "app", "by_class",
       "item version title? tags? fields? bound_upstreams? merge? remove_fields?",
       "VaultItemMeta", hide="fields"),
    _m("trash_item", "app", "by_class", "item", "{}"),
    _m("restore_item", "app", "by_class", "item", "VaultItemMeta"),  # out of the trash
    _m("decrypt_for_reveal", "app", "by_class", "item field approval?", "{value}",
       hide="approval", approval="vault.reveal"),
    _m("totp_code", "app", "by_class", "item approval?", "{code,valid_until}",
       hide="approval", approval="vault.totp"),
    _m("blob_put", "app", "by_class", "item seq data last", "{blob_id}", hide="data"),
    _m("blob_get", "app", "by_class", "item blob_id seq approval?", "{data,last}",
       hide="approval", approval="vault.reveal"),
    # ---- connector slots (ARCH §4.5, §4.11; ADR 0020 #19)
    _m("declare_slots", "app", "none", "upstream_id inputs outputs", "{}"),
    _m("bind_slot", "app", "by_class", "upstream_id slot item field? password? approval?",
       "{}", hide="password approval", approval="vault.bind"),
    _m("set_slot", "app", "none", "upstream_id slot value", "{ref}", hide="value"),
    _m("resolve_slots", _ANY, "by_class", "upstream_id refs", "{values:{slot:value}}"),
    # tool-argument ``$secret`` refs (ARCH §4.5, ADR 0093): an owner item reaches an
    # instance only when that instance is in the item's ``bound_upstreams``
    _m("resolve_bound", "app", "by_class", "upstream_id item field", "{value}"),
    _m("write_output", "app", "none", "upstream_id slot value", "{ref}", hide="value"),
    _m("unbind", "app", "none", "upstream_id", "{count}"),
    # ---- server-key class sealing for other modules' rows (ARCH §7.2, §4.9)
    _m("seal", "app worker", "none", "purpose aad data", "{data}", hide="data"),
    _m("unseal", "app worker", "none", "purpose aad data", "{data}"),
    # ---- backups (ADR 0074 #4, ADR 0078): the server keys travel only wrapped by VK
    _m("wrap_server_key", "app", "unlocked", "app_keys", "{wrapped}", hide="app_keys"),
    _m("unwrap_server_key", "app", "unlocked", "wrapped", "{app_keys,service_ready}",
       hide="wrapped"),
)
RPC_METHODS: Mapping[str, RpcMethod] = {m.name: m for m in _METHODS}

# What the worker may never do, spelled out for the acceptance test (PLAN M3).
WORKER_DENIED: frozenset[str] = frozenset(n for n, m in RPC_METHODS.items()
                                          if not m.allows("worker"))


REVEAL_TARGET = ApprovalTarget("reveal_open")  # ``vault.policy`` for turning it on


def bind_target(upstream_id: str, slot: str, item: str, field: str) -> ApprovalTarget:
    """What a ``vault.bind`` approval covers: this field of this item, for this slot of this
    connector instance and nothing else."""
    return ApprovalTarget(item, f"{field}>{upstream_id}/{slot}")


def policy_target(relock_after_s: int | None, max_unlock_s: int | None) -> ApprovalTarget:
    """What a ``vault.policy`` approval covers: exactly these new timer values (``-`` =
    unchanged). A longer inactivity timer or absolute lifetime is a widening (ADR 0051)."""
    def one(v: int | None) -> str:
        return "-" if v is None else str(int(v))

    return ApprovalTarget(f"vault-policy:{one(relock_after_s)}:{one(max_unlock_s)}")


def policy_widens(relock_after_s: int | None, max_unlock_s: int | None, *,
                  current_relock_s: int, current_max_s: int) -> bool:
    """True when the new values keep the vault unlocked longer than now (0 = no limit)."""
    if relock_after_s is not None and relock_after_s > current_relock_s:
        return True
    if max_unlock_s is None or current_max_s == 0:
        return False
    return max_unlock_s == 0 or max_unlock_s > current_max_s


def check_role(method: str, role: str) -> RpcMethod:
    """The method record, or ``VaultInvalidParams`` (unknown) / ``VaultForbidden``."""
    m = RPC_METHODS.get(method)
    if m is None:
        raise VaultInvalidParams(f"unknown method {method}")
    if not m.allows(role):
        raise VaultForbidden(f"role {role} may not call {method}")
    return m


def request(method: str, params: Mapping[str, Any], request_id: int | str) -> dict[str, Any]:
    """A JSON-RPC request object, with parameter names checked against the schema."""
    m = RPC_METHODS.get(method)
    if m is None:
        raise VaultInvalidParams(f"unknown method {method}")
    known = {p.rstrip("?") for p in m.params}
    required = {p for p in m.params if not p.endswith("?")}
    if extra := set(params) - known:
        raise VaultInvalidParams(f"{method}: unknown params {sorted(extra)}")
    if missing := required - set(params):
        raise VaultInvalidParams(f"{method}: missing params {sorted(missing)}")
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params),
            "v": RPC_VERSION}


def error_response(request_id: int | str | None, exc: BaseException) -> dict[str, Any]:
    """A JSON-RPC error object. The message is the code only: never exception text."""
    code = error_code(exc)
    return {"jsonrpc": "2.0", "id": request_id,
            "error": {"code": ERROR_CODES[code][1], "message": code, "data": {"code": code}}}


# ------------------------------------------------------------------ results

@dataclass(frozen=True)
class VaultStatus:
    state: VaultState
    service_ready: bool = True  # server-key class usable (independent of the lock)
    unlocked_at: datetime | None = None
    last_activity: datetime | None = None
    relock_at: datetime | None = None  # min(inactivity, absolute lifetime)
    relock_after_s: int = DEFAULT_RELOCK_S
    max_unlock_s: int = DEFAULT_MAX_UNLOCK_S
    locked_reason: LockReason | None = None
    passkeys: int = 0  # pinned
    prf_passkeys: int = 0  # of them, able to unlock
    totp: bool = False  # vaultd holds the approval TOTP secret (``totp_set``, ADR 0095)
    # reveals need no per-value approval while unlocked (ADR 0096; default on)
    reveal_open: bool = True

    @property
    def locked(self) -> bool:
        return self.state != "unlocked"


@dataclass(frozen=True)
class VaultItemMeta:
    """Plaintext metadata only (ARCH §6.5). Field names are listed, values never."""

    id: str  # "v_..."
    type: ItemType
    cls: SecretClass
    title: str
    tags: tuple[str, ...] = ()
    bound_upstreams: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    version: int = 1
    origin: str = "manual"  # manual | migration | federation:<group> | output:<upstream>/<slot>
    blobs: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    trashed_at: datetime | None = None  # set only in a ``trashed=True`` listing


@dataclass(frozen=True)
class PinnedPasskey:
    credential_id: str  # b64url
    label: str
    prf: bool = False


@dataclass(frozen=True)
class TotpCode:
    code: str = field(repr=False)
    valid_until: datetime | None = None


# ------------------------------------------------------------------ client contract

class VaultClient(Protocol):
    """Typed client of vaultd for one peer role. Raises the exceptions of ``ERROR_CODES``;
    transport trouble is ``VaultUnavailable``. Real: ``selfmcp_vaultd.client`` (WS-Vault);
    fake: ``selfmcp_core.testing.vault_fakes.FakeVault``.

    ``selfmcp_core.vault_secrets.VaultSecrets`` turns any ``VaultClient`` into the
    ``SecretResolver`` + ``SecretSink`` the gateway and the connector module already use.
    """

    @property
    def role(self) -> VaultRole: ...

    # state
    async def status(self) -> VaultStatus: ...
    async def init(self, password: str) -> str: ...  # -> recovery phrase, shown once
    async def unlock(self, *, password: str | None = None, prf: bytes | None = None,
                     credential_id: str | None = None,
                     recovery_phrase: str | None = None) -> VaultStatus: ...
    async def lock(self, reason: LockReason = "manual") -> VaultStatus: ...
    async def touch(self) -> VaultStatus: ...  # every owner tool call; resets inactivity
    # max_unlock_s: 0 (off, needs ``password``) or 1 h - 90 d. Any widening needs
    # ``password`` or a ``vault.policy`` approval for ``policy_target`` (ADR 0051).
    async def set_policy(self, *, relock_after_s: int | None = None,
                         max_unlock_s: int | None = None,
                         reveal_open: bool | None = None,
                         password: str | None = None,
                         approval: ApprovalToken | None = None) -> VaultStatus: ...
    # -> {"prf_passkeys": n, "recovery": bool}: the other ways in that still open the vault
    async def change_password(self, old: str, new: str, *,
                              drop_wraps: bool = False) -> Mapping[str, Any]: ...
    async def rotate_recovery(self, password: str) -> str: ...  # -> new phrase, shown once

    # owner factors
    async def passkey_pin(self, credential_id: str, public_key: bytes, sign_count: int,
                          label: str, *, password: str | None = None,
                          approval: ApprovalToken | None = None) -> int: ...
    # The next three change what proves the owner, so each needs the vault password or an
    # approval verified against the factors already pinned (``passkey.remove``,
    # ``passkey.prf`` signed by that very passkey, ``totp.set``).
    async def passkey_unpin(self, credential_id: str, *, password: str | None = None,
                            approval: ApprovalToken | None = None) -> int: ...
    async def passkey_list(self) -> list[PinnedPasskey]: ...
    async def prf_enroll(self, credential_id: str, prf: bytes, *, password: str | None = None,
                         approval: ApprovalToken | None = None) -> None: ...
    async def totp_set(self, secret: str, code: str, *, password: str | None = None,
                       approval: ApprovalToken | None = None) -> None: ...
    # -> (nonce, expires_at). Every approval vaultd verifies must carry a nonce it issued.
    async def approval_challenge(self, action: str,
                                 target: ApprovalTarget) -> tuple[bytes, datetime]: ...
    async def approval_verify(self, approval: ApprovalToken) -> Mapping[str, Any]: ...

    # items
    # ``trashed=True``: only the items in the trash (metadata, for restore; ADR 0096)
    async def list_meta(self, *, query: str | None = None, type: ItemType | None = None,
                        cls: SecretClass | None = None,
                        upstream_id: str | None = None,
                        trashed: bool = False) -> list[VaultItemMeta]: ...
    async def add_item(self, type: ItemType, cls: SecretClass, title: str,
                       fields: Mapping[str, str], *, tags: Sequence[str] = (),
                       bound_upstreams: Sequence[str] = ()) -> VaultItemMeta: ...
    async def update_item(self, item: str, version: int, *, title: str | None = None,
                          tags: Sequence[str] | None = None,
                          fields: Mapping[str, str] | None = None,
                          bound_upstreams: Sequence[str] | None = None,
                          merge: bool = False,
                          remove_fields: Sequence[str] = ()) -> VaultItemMeta: ...
    # ``merge`` (ADR 0096): ``fields`` set or replace those fields and keep the others;
    # ``remove_fields`` drops fields by name. Without ``merge``, ``fields`` is the full set.
    async def trash_item(self, item: str) -> None: ...
    async def restore_item(self, item: str) -> VaultItemMeta: ...
    # ``approval`` may be None only while ``reveal_open`` is on (ADR 0096)
    async def decrypt_for_reveal(self, item: str, field: str,
                                 approval: ApprovalToken | None) -> str: ...
    async def totp_code(self, item: str, approval: ApprovalToken | None) -> TotpCode: ...

    # connector slots
    async def declare_slots(self, upstream_id: str, inputs: Sequence[str],
                            outputs: Sequence[str]) -> None: ...
    # a ``personal`` owner item needs ``password`` or a ``vault.bind`` approval for
    # ``bind_target(upstream_id, slot, item, field)``
    async def bind_slot(self, upstream_id: str, slot: str, item: str,
                        field: str | None = None, *, password: str | None = None,
                        approval: ApprovalToken | None = None) -> None: ...
    async def set_slot(self, upstream_id: str, slot: str, value: str) -> str: ...
    async def resolve_slots(self, upstream_id: str,
                            refs: Mapping[str, str]) -> dict[str, str]: ...
    # one field of an owner item for a tool argument; refused unless ``upstream_id`` is in
    # the item's ``bound_upstreams`` (ADR 0093); never counts as vault activity
    async def resolve_bound(self, upstream_id: str, item: str, field: str) -> str: ...
    async def write_output(self, upstream_id: str, slot: str, value: str) -> str: ...
    async def unbind(self, upstream_id: str) -> int: ...

    # server-key sealing
    async def seal(self, purpose: SealPurpose, aad: bytes, data: bytes) -> bytes: ...
    async def unseal(self, purpose: SealPurpose, aad: bytes, data: bytes) -> bytes: ...

    # backups (ADR 0078): ``app_keys`` = the app's key files by name. The result seals them
    # and vaultd's own ``server.key`` under VK; ``unwrap_server_key`` installs vaultd's key
    # (only one that opens this vault's service class) and hands the app keys back.
    async def wrap_server_key(self, app_keys: Mapping[str, bytes]) -> bytes: ...
    async def unwrap_server_key(self, wrapped: bytes) -> dict[str, bytes]: ...


def schema_markdown() -> str:
    """The method table of ``docs/schemas/vaultd-rpc.md`` (a test keeps them identical)."""
    rows = ["| Method | Roles | Needs | Params (`?` optional) | Result | Approval |",
            "|---|---|---|---|---|---|"]
    for m in _METHODS:
        roles = ", ".join(r for r in ROLES if r in m.roles)
        params = ", ".join(f"`{p}`" for p in m.params) or "—"
        rows.append(f"| `{m.name}` | {roles} | {m.needs} | {params} | `{m.result}` | "
                    f"{m.approval or '—'} |")
    return "\n".join(rows)
