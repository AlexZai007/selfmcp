"""``VaultProvider``: builtin ``vault_*`` tools (ARCH §6.5).

``vault_list`` and ``vault_add`` never return a secret. ``vault_reveal`` and ``vault_totp``
are always approval-gated, not configurable: the first call returns an approve link, the
second (with ``request_id``) returns the value once the owner approved with a passkey.
"""

from __future__ import annotations

import re
from typing import Any, Literal, get_args

from selfmcp_core.contracts import CallContext, ToolDef, ToolResult
from selfmcp_core.contracts.approvals import ApprovalError
from selfmcp_core.contracts.secrets import SecretError, VaultLocked
from selfmcp_core.contracts.tools import ToolsChangedCallback
from selfmcp_core.contracts.vault import (
    ItemType,
    VaultInvalidParams,
    VaultRateLimited,
    VaultUnavailable,
    VaultUninitialized,
)
from selfmcp_server.modules.vault.service import (
    LOCKED_TEXT,
    Hidden,
    RevealAction,
    VaultService,
    VaultToolError,
)

NAMESPACE = "vault"
PROVIDER_ID = "builtin_vault"
TYPES = list(get_args(ItemType))


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required,
            "additionalProperties": False}


_ITEM = {"type": "string", "description": "Vault item id from vault_list, e.g. 'v_…'."}
_REQ = {"type": "string", "description": "request_id from the first call, to collect the "
        "value after the owner approved."}

TOOLS: list[ToolDef] = [
    ToolDef(
        name="vault_list",
        description="List the owner's vault items: ids, titles, types and field names. "
                    "Never returns secret values.",
        input_schema=_obj({
            "query": {"type": "string", "description": "Words from the title or tags."},
            "type": {"type": "string", "enum": TYPES},
        }, []),
        effect="read", annotations={"readOnlyHint": True}),
    ToolDef(
        name="vault_add",
        description="Store a new secret in the owner's vault (password, token, card, note, "
                    "TOTP seed in field 'seed'). Use only when the owner asks.",
        input_schema=_obj({
            "title": {"type": "string"},
            "type": {"type": "string", "enum": TYPES},
            "fields": {"type": "object", "additionalProperties": {"type": "string"},
                       "description": "Field name -> secret value."},
            "tags": {"type": "array", "items": {"type": "string"}},
            "use_with": {"type": "array", "items": {"type": "string"},
                         "description": "Services (namespaces from search_tools) that may "
                         "receive this item as a {\"$secret\": \"<id>/<field>\"} tool "
                         "argument. Only set at creation; empty = no service."},
        }, ["title", "type", "fields"]),
        effect="write", annotations={"readOnlyHint": False, "destructiveHint": False}),
    ToolDef(
        name="vault_update",
        description="Change a vault item: rename it, set or replace some fields, remove "
                    "fields. Fields not named stay as they are. Use only when the owner asks. "
                    "Depending on the owner's settings it happens at once or returns a link "
                    "for the owner to approve.",
        input_schema=_obj({
            "item": _ITEM,
            "title": {"type": "string"},
            "fields": {"type": "object", "additionalProperties": {"type": "string"},
                       "description": "Field name -> new secret value."},
            "remove_fields": {"type": "array", "items": {"type": "string"}},
            "tags": {"type": "array", "items": {"type": "string"}},
        }, ["item"]),
        effect="write", annotations={"readOnlyHint": False, "destructiveHint": True}),
    ToolDef(
        name="vault_delete",
        description="Move a vault item to the vault trash (the owner can restore it in the "
                    "panel). Use only when the owner asks. Depending on the owner's settings "
                    "it happens at once or returns a link for the owner to approve.",
        input_schema=_obj({"item": _ITEM}, ["item"]),
        effect="write", annotations={"readOnlyHint": False, "destructiveHint": True}),
    ToolDef(
        name="vault_reveal",
        description="See one field of a vault item. Depending on the owner's settings the "
                    "value comes back at once, or the first call returns a link for the owner "
                    "to approve; then call again with request_id.",
        input_schema=_obj({"item": _ITEM,
                           "field": {"type": "string", "description": "Field name."},
                           "request_id": _REQ}, ["item", "field"]),
        effect="read", annotations={"readOnlyHint": True}, sensitive_output=True),
    ToolDef(
        name="vault_totp",
        description="Ask for the current one-time code of a TOTP item. Needs the owner's "
                    "passkey approval, like vault_reveal.",
        input_schema=_obj({"item": _ITEM, "request_id": _REQ}, ["item"]),
        effect="read", annotations={"readOnlyHint": True}, sensitive_output=True),
]


SERVICE_RE = re.compile(r"^(u_)?[a-z0-9][a-z0-9_]{0,31}$")


def _error(code: str, message: str, **extra: Any) -> ToolResult:
    return ToolResult.text(f"Error ({code}): {message}",
                           structured={"error": code, "message": message, **extra},
                           is_error=True)


class VaultProvider:
    id: str = PROVIDER_ID
    namespace: str = NAMESPACE
    kind: Literal["builtin", "remote", "runner"] = "builtin"

    def __init__(self, service: VaultService) -> None:
        self.service = service
        self._callbacks: list[ToolsChangedCallback] = []

    async def list_tools(self) -> list[ToolDef]:
        return list(TOOLS)

    def on_tools_changed(self, cb: ToolsChangedCallback) -> None:
        self._callbacks.append(cb)  # static tool set

    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        handler = {"vault_list": self._list, "vault_add": self._add,
                   "vault_update": self._update, "vault_delete": self._delete,
                   "vault_reveal": self._reveal, "vault_totp": self._totp}.get(name)
        if handler is None:
            return _error("unknown_tool", f"unknown vault tool: {name}")
        if not isinstance(args, dict):
            return _error("invalid_argument", "arguments must be an object")
        try:
            return await handler(args, ctx)
        except VaultToolError as e:
            return _error(e.code, e.message, **e.extra)
        except (VaultLocked, VaultUninitialized) as e:
            text = LOCKED_TEXT if isinstance(e, VaultLocked) else (
                'The vault is not set up yet. Tell the owner: "Open your SelfMCP panel and '
                'create the vault."')
            return _error("vault_locked", text)
        except VaultUnavailable:
            return _error("vault_unavailable", "the vault service is not reachable right now")
        except VaultRateLimited:
            return _error("rate_limited", "too many vault requests; try again in a minute")
        except VaultInvalidParams:
            return _error("invalid_argument", f"bad arguments for {name}")
        except (SecretError, ApprovalError) as e:  # stable code, never exception text
            return _error(getattr(e, "code", "vault_error"), "the vault refused this request")

    # ---- handlers
    async def _list(self, a: dict[str, Any], ctx: CallContext) -> ToolResult:
        d = await self.service.list_items(ctx.principal, query=_opt(a, "query"),
                                          type=_type(a, False))
        if not d["items"]:
            text = "No matching vault items."
        else:
            text = "\n".join(
                f"- {i['id']} [{i['type']}] {i['title']} (fields: {', '.join(i['fields'])}"
                + (f"; documents: {', '.join(i['documents'])}" if i.get("documents") else "")
                + ")" for i in d["items"])
        if d["vault"] != "unlocked":
            text += f"\nVault is {d['vault']}: personal items cannot be used until unlocked."
        return ToolResult.text(text, structured=d)

    async def _add(self, a: dict[str, Any], ctx: CallContext) -> ToolResult:
        fields = a.get("fields")
        if not isinstance(fields, dict) or not fields or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in fields.items()):
            raise VaultToolError("invalid_argument", "'fields' must map names to strings")
        tags = a.get("tags")
        if tags is not None and not (isinstance(tags, list)
                                     and all(isinstance(t, str) for t in tags)):
            raise VaultToolError("invalid_argument", "'tags' must be a list of strings")
        use_with = a.get("use_with")
        if use_with is not None and not (isinstance(use_with, list) and all(
                isinstance(u, str) and SERVICE_RE.match(u) for u in use_with)):
            raise VaultToolError("invalid_argument", "'use_with' must list service names")
        bound = [u if u.startswith("u_") else f"u_{u}" for u in use_with or []]
        svc = self.service
        if not svc.allowed(ctx.principal, "vault.add"):
            svc._owner(ctx.principal)
            for v in fields.values():
                svc.scrubber.add_secret(v)
            title, typ = _req(a, "title"), _type(a, True)
            return self._asked(*svc.file_request("vault.edit", {
                "op": "add", "title": title, "type": typ, "fields": Hidden(fields),
                "tags": tags or [], "use_with": bound, "client": ctx.principal.client_label}),
                what="Store this item")
        d = await svc.add(ctx.principal, _req(a, "title"), _type(a, True), fields, tags,
                          bound_upstreams=bound)
        return ToolResult.text(f"Stored {d['id']} \"{d['title']}\" "
                               f"(fields: {', '.join(d['fields'])}).", structured=d)

    @staticmethod
    def _shown(r: dict[str, Any], base: dict[str, Any]) -> ToolResult:
        return _shown_result(r, base)

    @staticmethod
    def _asked(request_id: str, url: str, *, what: str) -> ToolResult:
        return ToolResult.text(
            f'NOT DONE YET. {what} needs the owner\'s approval. Tell the owner: "Approve '
            f'here: {url}". Nothing changes until they approve.',
            structured={"status": "pending_approval", "request_id": request_id,
                        "approve_url": url})

    async def _update(self, a: dict[str, Any], ctx: CallContext) -> ToolResult:
        svc = self.service
        svc._owner(ctx.principal)
        item = _req(a, "item")
        fields = a.get("fields")
        if fields is not None and not (isinstance(fields, dict) and all(
                isinstance(k, str) and k and isinstance(v, str) for k, v in fields.items())):
            raise VaultToolError("invalid_argument", "'fields' must map names to strings")
        drop, tags = a.get("remove_fields"), a.get("tags")
        for name, v in (("remove_fields", drop), ("tags", tags)):
            if v is not None and not (isinstance(v, list) and all(isinstance(x, str)
                                                                  for x in v)):
                raise VaultToolError("invalid_argument", f"'{name}' must be a list of strings")
        title = _opt(a, "title")
        if not (fields or drop or tags is not None or title):
            raise VaultToolError("invalid_argument", "nothing to change")
        for v in (fields or {}).values():
            svc.scrubber.add_secret(v)
        meta = await svc.meta(item)
        if not svc.allowed(ctx.principal, "vault.write"):
            return self._asked(*svc.file_request("vault.edit", {
                "op": "update", "item": item, "title": title or meta.title,
                "fields": Hidden(fields or {}), "tags": tags, "remove_fields": drop or [],
                "client": ctx.principal.client_label}), what="Changing this item")
        m = await svc.update(item, title=title, fields=fields, tags=tags, remove_fields=drop)
        return ToolResult.text(f"Changed {m.id} \"{m.title}\" (fields: {', '.join(m.fields)}).",
                               structured={"id": m.id, "title": m.title,
                                           "fields": list(m.fields), "status": "done"})

    async def _delete(self, a: dict[str, Any], ctx: CallContext) -> ToolResult:
        svc = self.service
        svc._owner(ctx.principal)
        item = _req(a, "item")
        meta = await svc.meta(item)
        if not svc.allowed(ctx.principal, "vault.write"):
            return self._asked(*svc.file_request("vault.delete", {
                "item": item, "title": meta.title, "client": ctx.principal.client_label}),
                what="Deleting this item")
        await svc.trash(item)
        return ToolResult.text(f"Moved {item} \"{meta.title}\" to the vault trash. The owner "
                               "can restore it in the panel -> Vault.",
                               structured={"id": item, "status": "trashed"})

    async def _reveal(self, a: dict[str, Any], ctx: CallContext) -> ToolResult:
        return await self._gated(ctx, "vault.reveal", _req(a, "item"), _req(a, "field"),
                                 _opt(a, "request_id"))

    async def _totp(self, a: dict[str, Any], ctx: CallContext) -> ToolResult:
        return await self._gated(ctx, "vault.totp", _req(a, "item"), None,
                                 _opt(a, "request_id"))

    async def _gated(self, ctx: CallContext, action: RevealAction, item: str,
                     field: str | None, request_id: str | None) -> ToolResult:
        svc = self.service
        if request_id is None:
            got = await svc.reveal_now(ctx.principal, action, item, field)
            if got is not None:  # full access (ADR 0096): no approval link
                return self._shown(got, {"item": item, "field": field, "status": "revealed"})
            req = await svc.request(ctx.principal, action, item, field)
        else:
            req = svc.collect(ctx.principal, request_id)
            if (req.action, req.item, req.field) != (action, item, field):
                raise VaultToolError("not_found", "request_id belongs to another request")
        base = {"request_id": req.id, "item": req.item, "field": req.field}
        if req.status == "pending":
            url = svc.approve_url(req)
            return ToolResult.text(
                f'NOT REVEALED YET. Tell the owner: "Approve here: {url}". Then call this '
                f'tool again with request_id "{req.id}". Do not call it in a loop.',
                structured={**base, "status": "pending_approval", "approve_url": url,
                            "expires_at": req.expires_at.isoformat()})
        if req.status == "approved" and req.result is not None:
            return self._shown(svc.take(req), {**base, "status": "revealed"})
        if req.status == "rejected":
            return _error("rejected", "the owner declined to reveal this", **base)
        return _error("not_found", "this value was already collected or the request expired; "
                      "ask again without request_id", **base)


def _shown_result(r: dict[str, Any], base: dict[str, Any]) -> ToolResult:
    if r["kind"] == "image":
        return ToolResult(content=[{"type": "image", "data": r["data"],
                                    "mimeType": r["mime"]}], structured=base, revealed=True)
    if r["kind"] == "totp":
        return ToolResult(content=[{"type": "text", "text": f"{r['code']} (valid until "
                                    f"{r['valid_until']})"}],
                          structured={**base, "valid_until": r["valid_until"]}, revealed=True)
    return ToolResult(content=[{"type": "text", "text": r["value"]}], structured=base,
                      revealed=True)


def _req(a: dict[str, Any], key: str) -> str:
    v = a.get(key)
    if not isinstance(v, str) or not v.strip():
        raise VaultToolError("invalid_argument", f"'{key}' must be a non-empty string")
    return v


def _opt(a: dict[str, Any], key: str) -> str | None:
    v = a.get(key)
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise VaultToolError("invalid_argument", f"'{key}' must be a string")
    return v


def _type(a: dict[str, Any], required: bool) -> Any:
    v = a.get("type")
    if v is None and not required:
        return None
    if v not in TYPES:
        raise VaultToolError("invalid_argument", f"'type' must be one of {', '.join(TYPES)}")
    return v
