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
        # ADR 0096, set at registration: the owner's permission settings
        # (``modules.permissions.Permissions``) and the approvals module's
        # ``RequestSubject`` for owner-approved changes filed by a tool
        self.permissions: Callable[[], Any] = lambda: None
        self.owner_requests: Callable[[], Any] = lambda: None

    def allowed(self, principal: Principal, key: str) -> bool:
        from selfmcp_server.modules.permissions import allows

        return allows(self.permissions(), principal, key)

    def file_request(self, action: str, params: dict[str, Any]) -> tuple[str, str]:
        """An owner approval request (``/i/a_...``) for a change the policy says to ask
        about. Returns (request id, approve URL)."""
        reqs = self.owner_requests()
        if reqs is None:
            raise VaultToolError("not_available", "approvals are not available on this "
                                 "server, so this change cannot be asked for")
        req = reqs.create(action, params)
        return req.id, self._approve_url(req.id)

    async def reveal_now(self, principal: Principal, action: RevealAction, item: str,
                         field_name: str | None) -> dict[str, Any] | None:
        """Full access (ADR 0096): the value straight away, or None when vaultd still
        wants a per-value approval (``reveal_open`` off). A locked vault raises."""
        self._owner(principal)
        if not self.allowed(principal, "vault.reveal"):
            return None
        meta = await self._meta(item)
        st = await self.client.status()
        if meta.cls == "personal" and st.locked:
            raise VaultToolError("vault_locked", LOCKED_TEXT)
        if not getattr(st, "reveal_open", False):
            return None
        req = RevealRequest(id="direct", action=action, item=item, field=field_name,
                            item_title=meta.title, connection_id=principal.connection_id,
                            client_label=principal.client_label, created_at=self.clock.now(),
                            expires_at=self.clock.now())
        try:
            return await self._decrypt(req, None)
        except ApprovalError:
            return None

    async def meta(self, item: str) -> VaultItemMeta:
        return await self._meta(item)

    async def update(self, item: str, *, title: str | None = None,
                     fields: dict[str, str] | None = None, tags: list[str] | None = None,
                     remove_fields: list[str] | None = None) -> VaultItemMeta:
        """Change an item now (the caller checked the owner and the policy or an
        approval). ``fields`` are merged into the item; ``remove_fields`` go."""
        for v in (fields or {}).values():
            self.scrubber.add_secret(v)
        m = await self._meta(item)
        return await self.client.update_item(item, m.version, title=title, tags=tags,
                                             fields=fields or None, merge=True,
                                             remove_fields=remove_fields or ())

    async def trash(self, item: str) -> VaultItemMeta:
        m = await self._meta(item)
        await self.client.trash_item(item)
        return m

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
        # A Telegram button (ADR 0102) is not a proof vaultd can check: vaultd is asked
        # without one and answers only while ``reveal_open`` is on, so the bot never has
        # more power than the app already has; otherwise the owner opens the panel.
        proof = None if token.method == "telegram" else token
        try:
            req.result = await self._decrypt(req, proof)
        except (ApprovalError, SecretError):
            raise  # the request stays pending: a failed proof does not burn it
        req.status = "approved"
        req.pickup_until = self.clock.now() + timedelta(seconds=self.settings.pickup_ttl_s)
        return req

    async def _decrypt(self, req: RevealRequest,
                       token: ApprovalToken | None) -> dict[str, Any]:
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
            if token.method == "telegram":
                return Outcome(False, "This value needs your passkey or a code: open it "
                                      "in the panel.", status="needs_factor")
            return Outcome(False, "The approval was not accepted. Nothing was shown.",
                           status="failed")
        if req.status == "rejected":
            return Outcome(True, "Nothing was shown.", status="rejected")
        return Outcome(True, "Approved. Go back to your assistant: it can read the value "
                             "for the next two minutes.")


# ------------------------------------------------------------------ owner-approved changes
# (ADR 0096) filed by ``vault_add`` / ``vault_update`` / ``vault_delete`` when the owner's
# permissions say "ask"; decided on ``/i/a_...`` through ``RequestSubject``.

class Hidden:
    """Field values waiting for approval: never in a repr, a log line or the page."""

    __slots__ = ("values",)

    def __init__(self, values: dict[str, str]) -> None:
        self.values = dict(values)

    def __repr__(self) -> str:
        return f"<{len(self.values)} hidden values>"


class VaultEdit:
    """``vault.edit``: params ``{"op": "add"|"update", "item"?, "title"?, "type"?,
    "fields": Hidden, "tags"?, "use_with"?, "remove_fields"?}``."""

    def __init__(self, service: Callable[[], VaultService | None]) -> None:
        self._service = service

    def describe(self, params: Any) -> tuple[str, list[tuple[str, Any]], str | None]:
        op, fields = params.get("op"), params.get("fields")
        if op not in ("add", "update") or not isinstance(fields, Hidden | type(None)):
            raise _subject_error("a vault change needs an operation")
        names = sorted((fields.values if fields else {}).keys())
        rows: list[tuple[str, Any]] = [
            ("Item", params.get("title") or params.get("item")),
            ("Type", params.get("type")), ("Fields set", ", ".join(names) or None),
            ("Fields removed", ", ".join(params.get("remove_fields") or []) or None),
            ("Asked by", params.get("client"))]
        title = "Store a new vault item" if op == "add" else "Change a vault item"
        return title, rows, "Your assistant chose these values. Approve only if you asked."

    async def run(self, params: Any, token: ApprovalToken) -> Any:
        from selfmcp_server.modules.approvals.subjects import Outcome

        svc = self._service()
        if svc is None:
            return Outcome(False, "The vault is not available.", status="failed")
        fields = params["fields"].values if params.get("fields") else None
        try:
            if params["op"] == "add":
                m = await svc.client.add_item(
                    params["type"], "personal", params["title"], fields or {},
                    tags=params.get("tags") or [],
                    bound_upstreams=params.get("use_with") or [])
                return Outcome(True, f"Stored {m.id}.")
            await svc.update(params["item"], title=params.get("title"),
                             fields=fields, tags=params.get("tags"),
                             remove_fields=params.get("remove_fields"))
        except (VaultToolError, SecretError, VaultInvalidParams):
            return Outcome(False, "The vault refused this change (is it unlocked?).",
                           status="failed")
        return Outcome(True, "Changed.")


class VaultDelete:
    """``vault.delete``: params ``{"item", "title"}``: move to the vault trash."""

    def __init__(self, service: Callable[[], VaultService | None]) -> None:
        self._service = service

    def describe(self, params: Any) -> tuple[str, list[tuple[str, Any]], str | None]:
        if not isinstance(params.get("item"), str):
            raise _subject_error("a vault delete needs an item")
        return ("Move a vault item to the trash",
                [("Item", params.get("title") or params["item"]),
                 ("Asked by", params.get("client"))],
                "It can be restored from the trash in the panel -> Vault.")

    async def run(self, params: Any, token: ApprovalToken) -> Any:
        from selfmcp_server.modules.approvals.subjects import Outcome

        svc = self._service()
        if svc is None:
            return Outcome(False, "The vault is not available.", status="failed")
        try:
            await svc.trash(params["item"])
        except (VaultToolError, SecretError):
            return Outcome(False, "The vault refused this (is it unlocked?).",
                           status="failed")
        return Outcome(True, "Moved to the vault trash.")


def _subject_error(text: str) -> Exception:
    from selfmcp_server.modules.approvals.subjects import SubjectError

    return SubjectError(text)
