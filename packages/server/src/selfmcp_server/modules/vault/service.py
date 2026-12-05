"""Vault module logic: metadata for the model, adding items, and the reveal flow.

A reveal never happens inside a tool call. ``vault_reveal`` files a request and returns an
approve link; the owner approves on ``/i/<request id>`` with a passkey (or TOTP); the
approve page hands the token to ``RevealSubject.decide``, vaultd verifies it against the
keys it pinned and decrypts; the value then waits two minutes for the same connection to
collect it, once. The app never decides that a reveal is approved (ARCH §6.4, §6.5 S10).
"""

from __future__ import annotations

import base64
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import ApprovalError, ApprovalTarget, ApprovalToken
from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.secrets import SecretError, SecretNotFound, VaultLocked
from selfmcp_core.contracts.vault import (
    ItemType,
    VaultClient,
    VaultInvalidParams,
    VaultItemMeta,
    VaultStatus,
    VaultUnavailable,
)
from selfmcp_core.scrub import Scrubber, default_scrubber
from selfmcp_server.modules.vault.settings import VaultSettings

REQUEST_PREFIX = "r_"
BLOB_PREFIX = "b_"
LOCKED_TEXT = ('The vault is locked. Tell the owner: "Open your SelfMCP panel and unlock the '
               'vault." Do not send a link for unlocking.')
RevealAction = Literal["vault.reveal", "vault.totp"]


class VaultToolError(Exception):
    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


@dataclass
class RevealRequest:
    id: str
    action: RevealAction
    item: str
    field: str | None
    item_title: str
    connection_id: UUID
    client_label: str
    created_at: datetime
    expires_at: datetime
    status: Literal["pending", "approved", "rejected", "collected", "failed"] = "pending"
    result: dict[str, Any] | None = dc_field(default=None, repr=False)
    pickup_until: datetime | None = None

    @property
    def target(self) -> ApprovalTarget:
        return ApprovalTarget(self.item, self.field)


def _image_type(data: bytes) -> str | None:
    for magic, mime in ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
                        (b"GIF8", "image/gif")):
        if data.startswith(magic):
            return mime
    return "image/webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None


class VaultService:
    def __init__(self, client: VaultClient, *, settings: VaultSettings | None = None,
                 clock: Clock = system_clock, public_url: str = "",
                 scrubber: Scrubber | None = None,
                 approve_url: Callable[[str], str] | None = None) -> None:
        self.client, self.clock = client, clock
        self.settings = settings or VaultSettings()
        self.scrubber = scrubber if scrubber is not None else default_scrubber
        base = public_url.rstrip("/")
        self._approve_url = approve_url or (lambda rid: f"{base}/i/{rid}")
        self.requests: dict[str, RevealRequest] = {}

    # ---- helpers
    @staticmethod
    def _owner(principal: Principal) -> None:
        if not principal.is_owner:  # IMP-10: guests never reach the vault
            raise VaultToolError("forbidden", "the vault is available to the owner only")

    async def status(self) -> VaultStatus | None:
        try:
            return await self.client.status()
        except VaultUnavailable:
            return None

    async def _meta(self, item: str) -> VaultItemMeta:
        for m in await self.client.list_meta():
            if m.id == item:
                return m
        raise VaultToolError("not_found", f"no vault item {item}; use vault_list")

    def _sweep(self) -> None:
        now = self.clock.now()
        for rid, r in list(self.requests.items()):
            gone = (r.pickup_until or r.expires_at) <= now if r.status in (
                "pending", "approved") else r.expires_at + timedelta(minutes=10) <= now
            if gone:
                r.result = None
                del self.requests[rid]

    # ---- tools
    async def list_items(self, principal: Principal, *, query: str | None = None,
                   type: ItemType | None = None) -> dict[str, Any]:
        self._owner(principal)
        metas = await self.client.list_meta(query=query or None, type=type)
        st = await self.client.status()
        blob_ids = getattr(self.client, "blob_ids", None)
        items = []
        for m in metas[:200]:
            row: dict[str, Any] = {"id": m.id, "type": m.type, "title": m.title,
                                   "fields": list(m.fields), "tags": list(m.tags),
                                   "class": m.cls}
            if m.blobs and blob_ids is not None:
                row["documents"] = await blob_ids(m.id)
            items.append(row)
        return {"items": items, "vault": st.state, "truncated": len(metas) > 200}

    async def add(self, principal: Principal, title: str, type: ItemType,
                  fields: dict[str, str], tags: list[str] | None = None, *,
                  bound_upstreams: list[str] | None = None) -> dict[str, Any]:
        self._owner(principal)
        for v in fields.values():
            if isinstance(v, str):
                self.scrubber.add_secret(v)  # before anything is logged about this call
        # the caller typed the value itself, so binding it at creation lets nothing out
        # that the caller did not already hold (ADR 0093)
        m = await self.client.add_item(type, "personal", title, fields, tags=tags or [],
                                       bound_upstreams=sorted(set(bound_upstreams or [])))
        return {"id": m.id, "title": m.title, "type": m.type, "fields": list(m.fields),
                "use_with": list(m.bound_upstreams)}

    async def request(self, principal: Principal, action: RevealAction, item: str,
                      field_name: str | None) -> RevealRequest:
        """File a reveal request (no secret is touched) and return it for the approve link."""
        self._owner(principal)
        self._sweep()
        meta = await self._meta(item)
        if action == "vault.totp":
            if meta.type != "totp":
                raise VaultToolError("not_found", f"{item} is not a TOTP item")
        elif field_name not in meta.fields and not (
                field_name or "").startswith(BLOB_PREFIX):
            raise VaultToolError("not_found", f"{item} has no field {field_name!r}; "
                                 f"fields: {', '.join(meta.fields)}")
        if meta.cls == "personal" and (await self.client.status()).locked:
            raise VaultToolError("vault_locked", LOCKED_TEXT)
        for r in self.requests.values():
            if r.status == "pending" and (r.connection_id, r.action, r.item, r.field) == (
                    principal.connection_id, action, item, field_name):
                return r
        if sum(1 for r in self.requests.values() if r.status == "pending") \
                >= self.settings.max_pending:
            raise VaultToolError("rate_limited", "too many reveal requests are waiting")
        now = self.clock.now()
        req = RevealRequest(
            id=REQUEST_PREFIX + secrets.token_urlsafe(12), action=action, item=item,
            field=field_name, item_title=meta.title, connection_id=principal.connection_id,
            client_label=principal.client_label, created_at=now,
            expires_at=now + timedelta(seconds=self.settings.request_ttl_s))
        self.requests[req.id] = req
        return req

    def approve_url(self, req: RevealRequest) -> str:
        return self._approve_url(req.id)

    def collect(self, principal: Principal, request_id: str) -> RevealRequest:
        """The request as the calling connection may see it; an approved value is handed
        out once, to the connection that asked."""
        self._owner(principal)
        self._sweep()
        req = self.requests.get(request_id)
        if req is None or req.connection_id != principal.connection_id:
            raise VaultToolError("not_found", "no such reveal request (it may have expired); "
                                 "ask again without request_id")
        return req

    def take(self, req: RevealRequest) -> dict[str, Any]:
        result, req.result, req.status = req.result or {}, None, "collected"
        return result

    # ---- the approve page's side
    async def decide(self, request_id: str, token: ApprovalToken | None, *,
                     approve: bool) -> RevealRequest:
        """Called after the human factor verified. vaultd verifies the proof in ``token``
        again and consumes it; without that nothing is decrypted."""
        self._sweep()
        req = self.requests.get(request_id)
        if req is None or req.status != "pending":
            raise VaultToolError("not_found", "this request is no longer waiting")
        if not approve:
            req.status = "rejected"
            return req
        if token is None or not token.covers(req.action, req.target):
            raise VaultToolError("approval_mismatch", "this approval is for something else")
        try:
            req.result = await self._decrypt(req, token)
        except (ApprovalError, SecretError):
            raise  # the request stays pending: a failed proof does not burn it
        req.status = "approved"
        req.pickup_until = self.clock.now() + timedelta(seconds=self.settings.pickup_ttl_s)
        return req

    async def _decrypt(self, req: RevealRequest, token: ApprovalToken) -> dict[str, Any]:
        if req.action == "vault.totp":
            code = await self.client.totp_code(req.item, token)
            return {"kind": "totp", "code": code.code,
                    "valid_until": code.valid_until.isoformat() if code.valid_until else None}
        name = req.field or ""
        if name.startswith(BLOB_PREFIX) and hasattr(self.client, "blob_get"):
            data: bytes = await self.client.blob_get(req.item, name, token)
            mime = _image_type(data)
            if mime is None or len(data) > self.settings.max_image_bytes:
                raise SecretNotFound("document cannot be shown as an image")
            return {"kind": "image", "mime": mime, "data": base64.b64encode(data).decode()}
        if name.startswith(BLOB_PREFIX):
            raise VaultInvalidParams("documents need the vaultd client")
        return {"kind": "value", "value": await self.client.decrypt_for_reveal(
            req.item, name, token)}


class RevealSubject:
    """``/i/r_...`` for the approve page (``modules.approvals.subjects.Subject``)."""

    name = "vault_reveal"

    def __init__(self, service: VaultService) -> None:
        self.service = service

    async def load(self, item_id: str) -> Any:
        from selfmcp_server.modules.approvals.subjects import Pending, lines

        req = self.service.requests.get(item_id) if item_id.startswith(REQUEST_PREFIX) else None
        if req is None or req.status != "pending" \
                or self.service.clock.now() >= req.expires_at:
            return None
        what = "a one-time code" if req.action == "vault.totp" else "a vault secret"
        return Pending(
            id=req.id, action=req.action, target=req.target,
            title=f"Show {what} to your assistant",
            summary=lines([("Item", req.item_title), ("Field", req.field),
                           ("Asked by", req.client_label)]),
            warning="The assistant will see this value. Approve only if you asked for it.",
            expires_at=req.expires_at, approve_label="Show it", data=req)

    async def decide(self, pending: Any, token: ApprovalToken, *, approve: bool,
                     approvals: Any) -> Any:
        from selfmcp_server.modules.approvals.subjects import Outcome

        try:
            req = await self.service.decide(pending.id, token, approve=approve)
        except VaultToolError as e:
            return Outcome(False, e.message, status="failed")
        except VaultLocked:
            return Outcome(False, "The vault is locked. Unlock it in your panel, then ask "
                                  "the assistant again.", status="failed")
        except (ApprovalError, SecretError):  # codes only ever; never a value
            return Outcome(False, "The approval was not accepted. Nothing was shown.",
                           status="failed")
        if req.status == "rejected":
            return Outcome(True, "Nothing was shown.", status="rejected")
        return Outcome(True, "Approved. Go back to your assistant: it can read the value "
                             "for the next two minutes.")
