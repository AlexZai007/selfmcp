"""Vault: the owner's items in the panel (ADR 0096). Metadata only in lists; a value is
shown once, on the item page, after a passkey or a code that vaultd verifies itself
(``vault.reveal`` / ``vault.totp``). Editing values and deleting ask for the factor too
(``vault.edit`` / ``vault.delete``); delete moves the item to the vault trash, from which
it can be restored."""

from __future__ import annotations

import re
import secrets
from datetime import timedelta
from typing import Any, get_args

from fastapi.responses import Response

from selfmcp_core.contracts.approvals import ApprovalTarget, ApprovalToken
from selfmcp_core.contracts.vault import ItemType, VaultError
from selfmcp_server.panel.core import Panel, Rq

PAGE = "/panel/vault"
TYPES = get_args(ItemType)
ROWS = 6  # field rows on the add and edit forms
SHOWN_TTL = timedelta(seconds=60)
_ITEM = re.compile(r"^v_[A-Za-z0-9_-]{1,64}$")
_FIELD = re.compile(r"^[^#\s][^#]{0,63}$")


def _tags(raw: str) -> list[str]:
    return [t.strip()[:40] for t in raw.split(",") if t.strip()][:20]


def add(p: Panel) -> None:
    # (session hash, id) -> (expires, label, value): a revealed value waits here for one
    # page view of the owner who confirmed it, never longer than a minute
    shown: dict[tuple[bytes, str], tuple[Any, str, str]] = {}

    def sweep() -> None:
        now = p.d.clock.now()
        for k in [k for k, v in shown.items() if v[0] <= now]:
            del shown[k]

    async def status() -> Any:
        if p.d.vault is None:
            return None
        try:
            return await p.d.vault.status()
        except VaultError:
            return "unavailable"

    async def meta(item: str, *, trashed: bool = False) -> Any:
        if p.d.vault is None or not _ITEM.match(item):
            return None
        try:
            for m in await p.d.vault.list_meta(trashed=trashed):
                if m.id == item:
                    return m
        except VaultError:
            return None
        return None

    def form_fields(rq: Rq) -> dict[str, str]:
        out: dict[str, str] = {}
        for i in range(ROWS):
            name, value = rq.field(f"name{i}"), str(rq.form.get(f"value{i}", ""))
            if name and value and _FIELD.match(name):
                out[name] = value
        return out

    @p.get("/panel/vault")
    async def vault_page(rq: Rq) -> Response:
        st = await status()
        q = rq.query("q").strip()[:80]
        items: list[Any] = []
        trash: list[Any] = []
        if p.d.vault is not None and st != "unavailable":
            try:
                items = list(await p.d.vault.list_meta(query=q or None))
                trash = list(await p.d.vault.list_meta(trashed=True))
            except VaultError:
                items, trash = [], []
        return p.page(rq, "vault.html", section="vault", title_key="vault.title", st=st,
                      items=sorted(items, key=lambda m: m.title.lower()), trash=trash, q=q,
                      types=TYPES, rows=range(ROWS))

    @p.post("/panel/vault/add")
    async def vault_add(rq: Rq) -> Response:
        if p.d.vault is None:
            return p.go(PAGE, "vault_unavailable")
        title, typ, fields = rq.field("title")[:300], rq.field("type"), form_fields(rq)
        if not title or typ not in TYPES or not fields:
            return p.go(PAGE, "vault_item_bad")
        try:
            m = await p.d.vault.add_item(typ, "personal", title, fields,  # type: ignore[arg-type]
                                         tags=_tags(rq.field("tags")))
        except VaultError:
            return p.go(PAGE, "vault_item_refused")
        return p.go(f"{PAGE}/{m.id}", "vault_item_added")

    @p.get("/panel/vault/{item}")
    async def vault_item(rq: Rq) -> Response:
        item = rq.path("item")
        m = await meta(item)
        if m is None:
            return p.message(rq, "vault.unknown", 404, back=PAGE)
        sweep()
        value = None
        sid = rq.query("shown")
        if sid:
            got = shown.pop((rq.owner.id_hash, sid), None)
            value = (got[1], got[2]) if got is not None else None
        return p.page(rq, "vault_item.html", section="vault", title_key="vault.item_title",
                      m=m, st=await status(), value=value, rows=range(ROWS),
                      editable=m.cls == "personal" and m.origin == "manual")

    @p.post("/panel/vault/{item}/show")
    async def vault_show(rq: Rq) -> Response:
        item, name = rq.path("item"), rq.field("field")
        m = await meta(item)
        vault = p.d.vault
        if m is None or vault is None:
            return p.go(PAGE)
        back = f"{PAGE}/{item}"
        session_hash = rq.owner.id_hash
        if name == "#totp" and m.type == "totp":
            async def code(token: ApprovalToken) -> str:
                got = await vault.totp_code(item, token)
                return f"{back}?shown={stash_for(session_hash, '#totp', got.code)}"

            return await p.confirm(rq, "vault.totp", ApprovalTarget(item), back=back,
                                   run=code, consume=False, summary=p.t("confirm.vault_totp"),
                                   details=[(p.t("vault.item"), m.title)])
        if name not in m.fields:
            return p.go(back)

        async def reveal(token: ApprovalToken) -> str:
            value = await vault.decrypt_for_reveal(item, name, token)
            return f"{back}?shown={stash_for(session_hash, name, value)}"

        return await p.confirm(rq, "vault.reveal", ApprovalTarget(item, name), back=back,
                               run=reveal, consume=False, summary=p.t("confirm.vault_reveal"),
                               details=[(p.t("vault.item"), m.title),
                                        (p.t("vault.field"), name)])

    def stash_for(session_hash: bytes, label: str, value: str) -> str:
        sweep()
        sid = secrets.token_urlsafe(12)
        shown[(session_hash, sid)] = (p.d.clock.now() + SHOWN_TTL, label, value)
        return sid

    @p.post("/panel/vault/{item}/edit")
    async def vault_edit(rq: Rq) -> Response:
        item = rq.path("item")
        m = await meta(item)
        vault = p.d.vault
        if m is None or vault is None or m.cls != "personal" or m.origin != "manual":
            return p.go(PAGE)
        back = f"{PAGE}/{item}"
        title = rq.field("title")[:300] or None
        tags = _tags(rq.field("tags"))
        fields = form_fields(rq)
        drop = [f for f in m.fields if rq.field(f"remove.{f}") == "1"]
        version = m.version
        if title == m.title:
            title = None
        if tags == list(m.tags):
            tags_arg: list[str] | None = None
        else:
            tags_arg = tags
        if not (title or fields or drop or tags_arg is not None):
            return p.go(back, "vault_nothing")
        if set(m.fields) - set(drop) | set(fields) == set():
            return p.go(back, "vault_item_bad")

        async def run(_token: ApprovalToken) -> str:
            try:
                await vault.update_item(item, version, title=title, tags=tags_arg,
                                        fields=fields or None, merge=True,
                                        remove_fields=drop)
            except VaultError:
                return back + "?m=vault_item_refused"
            return back + "?m=vault_item_saved"

        names = ", ".join(sorted(fields)) or "-"
        return await p.confirm(
            rq, "vault.edit", item, back=back, run=run, summary=p.t("confirm.vault_edit"),
            details=[(p.t("vault.item"), m.title), (p.t("vault.new_title"), title or "-"),
                     (p.t("vault.fields_set"), names),
                     (p.t("vault.fields_removed"), ", ".join(drop) or "-")])

    @p.post("/panel/vault/{item}/delete")
    async def vault_delete(rq: Rq) -> Response:
        item = rq.path("item")
        m = await meta(item)
        vault = p.d.vault
        if m is None or vault is None:
            return p.go(PAGE)

        async def run(_token: ApprovalToken) -> str:
            try:
                await vault.trash_item(item)
            except VaultError:
                return f"{PAGE}/{item}?m=vault_item_refused"
            return PAGE + "?m=vault_item_trashed"

        return await p.confirm(rq, "vault.delete", item, back=f"{PAGE}/{item}", run=run,
                               summary=p.t("confirm.vault_delete"),
                               details=[(p.t("vault.item"), m.title)])

    @p.post("/panel/vault/{item}/restore")
    async def vault_restore(rq: Rq) -> Response:
        item = rq.path("item")
        vault = p.d.vault
        restore = getattr(vault, "restore_item", None)
        if restore is None or await meta(item, trashed=True) is None:
            return p.go(PAGE)
        try:
            await restore(item)
        except VaultError:
            return p.go(PAGE, "vault_item_refused")
        return p.go(f"{PAGE}/{item}", "vault_item_restored")
