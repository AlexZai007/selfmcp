"""``VaultdClient``: the typed client of vaultd over its Unix socket (``VaultClient``).

One connection, one request at a time, reopened when it went away. Every transport problem
is ``VaultUnavailable``; every daemon error is the exception ``ERROR_CODES`` names for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import datetime
from typing import Any

from selfmcp_core.contracts.approvals import (
    ApprovalTarget,
    ApprovalToken,
    b64url,
    b64url_decode,
)
from selfmcp_core.contracts.vault import (
    BLOB_CHUNK_BYTES,
    MAX_MESSAGE_BYTES,
    SOCKET_PATH,
    ItemType,
    LockReason,
    PinnedPasskey,
    SealPurpose,
    SecretClass,
    TotpCode,
    VaultItemMeta,
    VaultRole,
    VaultStatus,
    VaultUnavailable,
    error_from_wire,
    request,
)


def _wire(approval: ApprovalToken | None) -> dict[str, Any] | None:
    return None if approval is None else approval.to_wire()


def _dt(v: Any) -> datetime | None:
    return datetime.fromisoformat(v) if isinstance(v, str) else None


def status_from_wire(d: Mapping[str, Any]) -> VaultStatus:
    return VaultStatus(
        state=d["state"], service_ready=bool(d.get("service_ready", True)),
        unlocked_at=_dt(d.get("unlocked_at")), last_activity=_dt(d.get("last_activity")),
        relock_at=_dt(d.get("relock_at")), relock_after_s=int(d["relock_after_s"]),
        max_unlock_s=int(d["max_unlock_s"]), locked_reason=d.get("locked_reason"),
        passkeys=int(d.get("passkeys", 0)), prf_passkeys=int(d.get("prf_passkeys", 0)),
        totp=bool(d.get("totp", False)), reveal_open=bool(d.get("reveal_open", False)))


def meta_from_wire(d: Mapping[str, Any]) -> VaultItemMeta:
    return VaultItemMeta(
        id=d["id"], type=d["type"], cls=d["cls"], title=d["title"], tags=tuple(d.get("tags", ())),
        bound_upstreams=tuple(d.get("bound_upstreams", ())), fields=tuple(d.get("fields", ())),
        version=int(d.get("version", 1)), origin=d.get("origin", "manual"),
        blobs=int(d.get("blobs", 0)), created_at=_dt(d.get("created_at")),
        updated_at=_dt(d.get("updated_at")), trashed_at=_dt(d.get("trashed_at")))


class VaultdClient:
    def __init__(self, path: str = SOCKET_PATH, *, role: VaultRole = "app",
                 timeout: float = 30.0) -> None:
        # ``role`` is what this process expects to be; vaultd decides from the peer uid.
        self._path, self._role, self._timeout = path, role, timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._ids = itertools.count(1)

    @property
    def role(self) -> VaultRole:
        return self._role

    async def close(self) -> None:
        w, self._reader, self._writer = self._writer, None, None
        if w is not None:
            w.close()
            with contextlib.suppress(Exception):
                await w.wait_closed()

    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._reader is not None and self._writer is not None \
                and not self._writer.is_closing() and not self._reader.at_eof():
            return self._reader, self._writer
        await self.close()
        self._reader, self._writer = await asyncio.open_unix_connection(
            self._path, limit=MAX_MESSAGE_BYTES + 4096)
        return self._reader, self._writer

    async def call(self, method: str, **params: Any) -> Any:
        """One RPC; ``None`` parameters are left out. Returns ``result``."""
        req = request(method, {k: v for k, v in params.items() if v is not None},
                      next(self._ids))
        async with self._lock:
            try:
                async with asyncio.timeout(self._timeout):
                    reader, writer = await self._connect()
                    writer.write(json.dumps(req, separators=(",", ":")).encode() + b"\n")
                    await writer.drain()
                    line = await reader.readline()
                if not line:
                    raise ConnectionError("closed")
                reply = json.loads(line)
                if not isinstance(reply, dict) or reply.get("id") not in (req["id"], None):
                    raise ValueError("malformed reply")
            except (OSError, TimeoutError, ValueError) as e:
                await self.close()
                raise VaultUnavailable("vaultd is not reachable") from e
        if "error" in reply:
            err = reply["error"] if isinstance(reply["error"], dict) else {}
            raise error_from_wire(str((err.get("data") or {}).get("code", "vault_error")))
        return reply.get("result")

    # ---- state
    async def status(self) -> VaultStatus:
        return status_from_wire(await self.call("status"))

    async def init(self, password: str) -> str:
        return str((await self.call("init", password=password))["recovery_phrase"])

    async def unlock(self, *, password: str | None = None, prf: bytes | None = None,
                     credential_id: str | None = None,
                     recovery_phrase: str | None = None) -> VaultStatus:
        return status_from_wire(await self.call(
            "unlock", password=password, prf=None if prf is None else b64url(prf),
            credential_id=credential_id, recovery_phrase=recovery_phrase))

    async def lock(self, reason: LockReason = "manual") -> VaultStatus:
        return status_from_wire(await self.call("lock", reason=reason))

    async def touch(self) -> VaultStatus:
        return status_from_wire(await self.call("touch"))

    async def set_policy(self, *, relock_after_s: int | None = None,
                         max_unlock_s: int | None = None,
                         reveal_open: bool | None = None,
                         password: str | None = None,
                         approval: ApprovalToken | None = None) -> VaultStatus:
        extra = {"reveal_open": reveal_open} if reveal_open is not None else {}
        return status_from_wire(await self.call("set_policy", relock_after_s=relock_after_s,
                                                max_unlock_s=max_unlock_s, password=password,
                                                approval=_wire(approval), **extra))

    async def change_password(self, old: str, new: str, *,
                              drop_wraps: bool = False) -> Mapping[str, Any]:
        return dict(await self.call("change_password", old=old, new=new,
                                    drop_wraps=drop_wraps))

    async def rotate_recovery(self, password: str) -> str:
        return str((await self.call("rotate_recovery", password=password))["recovery_phrase"])

    # ---- owner factors
    async def passkey_pin(self, credential_id: str, public_key: bytes, sign_count: int,
                          label: str, *, password: str | None = None,
                          approval: ApprovalToken | None = None) -> int:
        r = await self.call("passkey_pin", credential_id=credential_id,
                            public_key=b64url(public_key), sign_count=sign_count, label=label,
                            password=password,
                            approval=None if approval is None else approval.to_wire())
        return int(r["pinned"])

    async def passkey_unpin(self, credential_id: str, *, password: str | None = None,
                            approval: ApprovalToken | None = None) -> int:
        r = await self.call("passkey_unpin", credential_id=credential_id, password=password,
                            approval=_wire(approval))
        return int(r["pinned"])

    async def passkey_list(self) -> list[PinnedPasskey]:
        return [PinnedPasskey(p["credential_id"], p["label"], bool(p.get("prf")))
                for p in (await self.call("passkey_list"))["passkeys"]]

    async def prf_enroll(self, credential_id: str, prf: bytes, *, password: str | None = None,
                         approval: ApprovalToken | None = None) -> None:
        await self.call("prf_enroll", credential_id=credential_id, prf=b64url(prf),
                        password=password, approval=_wire(approval))

    async def totp_set(self, secret: str, code: str, *, password: str | None = None,
                       approval: ApprovalToken | None = None) -> None:
        await self.call("totp_set", secret=secret, code=code, password=password,
                        approval=_wire(approval))

    async def approval_challenge(self, action: str,
                                 target: ApprovalTarget) -> tuple[bytes, datetime]:
        r = await self.call("approval_challenge", action=action, target={
            "id": target.id, "field": target.field, "draft_id": target.draft_id})
        return b64url_decode(r["nonce"]), datetime.fromisoformat(r["expires_at"])

    async def approval_verify(self, approval: ApprovalToken) -> Mapping[str, Any]:
        return dict(await self.call("approval_verify", approval=approval.to_wire()))

    # ---- items
    async def list_meta(self, *, query: str | None = None, type: ItemType | None = None,
                        cls: SecretClass | None = None,
                        upstream_id: str | None = None,
                        trashed: bool = False) -> list[VaultItemMeta]:
        r = await self.call("list_meta", query=query, type=type, cls=cls,
                            upstream_id=upstream_id, **({"trashed": True} if trashed else {}))
        return [meta_from_wire(i) for i in r["items"]]

    async def add_item(self, type: ItemType, cls: SecretClass, title: str,
                       fields: Mapping[str, str], *, tags: Sequence[str] = (),
                       bound_upstreams: Sequence[str] = ()) -> VaultItemMeta:
        return meta_from_wire(await self.call(
            "add_item", type=type, cls=cls, title=title, fields=dict(fields), tags=list(tags),
            bound_upstreams=list(bound_upstreams)))

    async def update_item(self, item: str, version: int, *, title: str | None = None,
                          tags: Sequence[str] | None = None,
                          fields: Mapping[str, str] | None = None,
                          bound_upstreams: Sequence[str] | None = None,
                          merge: bool = False,
                          remove_fields: Sequence[str] = ()) -> VaultItemMeta:
        extra: dict[str, Any] = {}
        if merge:
            extra["merge"] = True
        if remove_fields:
            extra["remove_fields"] = list(remove_fields)
        return meta_from_wire(await self.call(
            "update_item", item=item, version=version, title=title,
            tags=None if tags is None else list(tags),
            fields=None if fields is None else dict(fields),
            bound_upstreams=None if bound_upstreams is None else list(bound_upstreams),
            **extra))

    async def trash_item(self, item: str) -> None:
        await self.call("trash_item", item=item)

    async def restore_item(self, item: str) -> VaultItemMeta:
        return meta_from_wire(await self.call("restore_item", item=item))

    async def decrypt_for_reveal(self, item: str, field: str,
                                 approval: ApprovalToken | None) -> str:
        r = await self.call("decrypt_for_reveal", item=item, field=field,
                            approval=_wire(approval))
        return str(r["value"])

    async def totp_code(self, item: str, approval: ApprovalToken | None) -> TotpCode:
        r = await self.call("totp_code", item=item, approval=_wire(approval))
        return TotpCode(str(r["code"]), _dt(r.get("valid_until")))

    # ---- blobs: streaming helpers over blob_put / blob_get (not part of ``VaultClient``)
    async def blob_put(self, item: str, data: bytes | AsyncIterator[bytes]) -> str:
        """Store one document as 1 MiB chunks; returns the blob id."""
        async def chunks() -> AsyncIterator[bytes]:
            if isinstance(data, bytes | bytearray):
                for i in range(0, max(len(data), 1), BLOB_CHUNK_BYTES):
                    yield bytes(data[i:i + BLOB_CHUNK_BYTES])
                return
            buf = b""
            async for part in data:
                buf += part
                while len(buf) > BLOB_CHUNK_BYTES:
                    yield buf[:BLOB_CHUNK_BYTES]
                    buf = buf[BLOB_CHUNK_BYTES:]
            yield buf

        seq, blob_id, prev = 0, "", None
        async for chunk in chunks():
            if prev is not None:
                blob_id = (await self.call("blob_put", item=item, seq=seq, data=b64url(prev),
                                           last=False))["blob_id"]
                seq += 1
            prev = chunk
        r = await self.call("blob_put", item=item, seq=seq, data=b64url(prev or b""), last=True)
        return str(r["blob_id"] or blob_id)

    async def blob_ids(self, item: str) -> list[str]:
        """Ids of the finished blobs of one item (metadata, no approval)."""
        for i in (await self.call("list_meta"))["items"]:
            if i["id"] == item:
                return [str(b) for b in i.get("blob_ids", ())]
        return []

    async def blob_stream(self, item: str, blob_id: str,
                          approval: ApprovalToken) -> AsyncIterator[bytes]:
        """Chunks of one blob. The approval (``vault.reveal``, target ``(item, blob_id)``)
        goes with the first chunk and opens the read for a minute."""
        seq, last = 0, False
        while not last:
            r = await self.call("blob_get", item=item, blob_id=blob_id, seq=seq,
                                approval=approval.to_wire() if seq == 0 else None)
            yield b64url_decode(r["data"])
            seq, last = seq + 1, bool(r["last"])

    async def blob_get(self, item: str, blob_id: str, approval: ApprovalToken) -> bytes:
        return b"".join([c async for c in self.blob_stream(item, blob_id, approval)])

    # ---- connector slots
    async def declare_slots(self, upstream_id: str, inputs: Sequence[str],
                            outputs: Sequence[str]) -> None:
        await self.call("declare_slots", upstream_id=upstream_id, inputs=list(inputs),
                        outputs=list(outputs))

    async def bind_slot(self, upstream_id: str, slot: str, item: str,
                        field: str | None = None, *, password: str | None = None,
                        approval: ApprovalToken | None = None) -> None:
        await self.call("bind_slot", upstream_id=upstream_id, slot=slot, item=item, field=field,
                        password=password, approval=_wire(approval))

    async def set_slot(self, upstream_id: str, slot: str, value: str) -> str:
        return str((await self.call("set_slot", upstream_id=upstream_id, slot=slot,
                                    value=value))["ref"])

    async def resolve_slots(self, upstream_id: str,
                            refs: Mapping[str, str]) -> dict[str, str]:
        r = await self.call("resolve_slots", upstream_id=upstream_id, refs=dict(refs))
        return dict(r["values"])

    async def resolve_bound(self, upstream_id: str, item: str, field: str) -> str:
        r = await self.call("resolve_bound", upstream_id=upstream_id, item=item, field=field)
        return str(r["value"])

    async def write_output(self, upstream_id: str, slot: str, value: str) -> str:
        return str((await self.call("write_output", upstream_id=upstream_id, slot=slot,
                                    value=value))["ref"])

    async def unbind(self, upstream_id: str) -> int:
        return int((await self.call("unbind", upstream_id=upstream_id))["count"])

    # ---- server-key sealing
    async def seal(self, purpose: SealPurpose, aad: bytes, data: bytes) -> bytes:
        r = await self.call("seal", purpose=purpose, aad=b64url(aad), data=b64url(data))
        return b64url_decode(r["data"])

    async def unseal(self, purpose: SealPurpose, aad: bytes, data: bytes) -> bytes:
        r = await self.call("unseal", purpose=purpose, aad=b64url(aad), data=b64url(data))
        return b64url_decode(r["data"])

    # ---- backups (ADR 0078)
    async def wrap_server_key(self, app_keys: Mapping[str, bytes]) -> bytes:
        r = await self.call("wrap_server_key",
                            app_keys={k: b64url(v) for k, v in app_keys.items()})
        return b64url_decode(r["wrapped"])

    async def unwrap_server_key(self, wrapped: bytes) -> dict[str, bytes]:
        r = await self.call("unwrap_server_key", wrapped=b64url(wrapped))
        return {str(k): b64url_decode(v) for k, v in dict(r["app_keys"]).items()}
