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
ROWS = 6  # field rows on the edit form
EXTRA = 3  # extra "name / value" rows on the add form
# ADR 0101: a password manager layout. Left: categories; middle: the list; right: one
# item. ``CATS`` maps a category to the item types it shows ("mcp": service items).
CATS: dict[str, tuple[str, ...]] = {
    "all": (), "login": ("login",), "keys": ("api_key", "token"), "card": ("card",),
    "note": ("note",), "document": ("document",), "ssh": ("ssh_key",), "totp": ("totp",),
    "mcp": (), "trash": ()}
CAT_ICONS = {"all": "vault", "login": "key", "keys": "key", "card": "file", "note": "notes",
             "document": "file", "ssh": "key", "totp": "clock", "mcp": "mcp",
             "trash": "trash"}
# the fields a new item of each type starts with: (name, input kind)
PRESET_FIELDS: dict[str, tuple[tuple[str, str], ...]] = {
    "login": (("username", "text"), ("password", "secret"), ("url", "text")),
    "api_key": (("key", "secret"), ("url", "text")),
    "token": (("token", "secret"),),
    "card": (("number", "secret"), ("holder", "text"), ("expiry", "text"),
             ("code", "secret")),
    "note": (("text", "area"),),
    "document": (("text", "area"),),
    "ssh_key": (("private_key", "area"), ("public_key", "area")),
    "totp": (("seed", "secret"),),
}
SECRET_NAMES = ("password", "secret", "key", "token", "code", "number", "seed", "private",
                "pass", "pin", "cvc", "cvv")


def looks_secret(name: str) -> bool:
    n = name.lower()
    return any(w in n for w in SECRET_NAMES)


def cat_of(m: Any) -> str:
    for k, types in CATS.items():
        if types and m.type in types:
            return k
    return "all"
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
        for name, value in rq.fields("f.").items():
            if value and _FIELD.match(name):
                out[name] = value
        for i in range(ROWS):
            name, value = rq.field(f"name{i}"), str(rq.form.get(f"value{i}", ""))
            if name and value and _FIELD.match(name):
                out[name] = value
        return out

    def allows(key: str) -> bool:
        """The owner's Permissions (ADR 0096) also decide what the owner's own panel asks a
        factor for (ADR 0101): ``allow`` acts at once, ``ask`` shows the approval sheet."""
        perms = p.d.permissions
        if perms is None:
            return False
        try:
            return bool(perms.get().choice(key) == "allow")
        except Exception:
            return False

    async def screen(rq: Rq, *, selected: Any = None, value: Any = None,
                     new_type: str | None = None, edit: bool = False) -> Response:
        st = await status()
        q = rq.query("q").strip()[:80]
        cat = rq.query("cat") if rq.query("cat") in CATS else (
            cat_of(selected) if selected is not None and rq.query("cat") == "" else "all")
        if selected is not None and getattr(selected, "trashed_at", None) is not None:
            cat = "trash"
        items: list[Any] = []
        trash: list[Any] = []
        if p.d.vault is not None and st != "unavailable":
            try:
                items = list(await p.d.vault.list_meta(query=q or None))
                trash = list(await p.d.vault.list_meta(trashed=True))
            except VaultError:
                items, trash = [], []
        counts = {k: 0 for k in CATS}
        counts["all"], counts["trash"] = len(items), len(trash)
        for m in items:
            counts[cat_of(m)] += int(cat_of(m) != "all")
            counts["mcp"] += int(m.cls == "service")
        if cat == "trash":
            shown = trash
        elif cat == "mcp":
            shown = [m for m in items if m.cls == "service"]
        elif CATS[cat]:
            shown = [m for m in items if m.type in CATS[cat]]
        else:
            shown = items
        shown = sorted(shown, key=lambda m: m.title.lower())
        return p.page(rq, "vault.html", section="vault", title_key="vault.title", st=st,
                      items=shown, trash=trash, q=q, cat=cat, cats=list(CATS),
                      cat_icons=CAT_ICONS, counts=counts, types=TYPES, m=selected,
                      value=value, new_type=new_type, presets=PRESET_FIELDS,
                      extra=range(EXTRA), rows=range(ROWS), edit=edit,
                      editable=selected is not None and selected.cls == "personal"
                      and selected.origin == "manual",
                      looks_secret=looks_secret, direct_reveal=bool(
                          st not in (None, "unavailable") and not st.locked
                          and st.reveal_open and allows("vault.reveal")))

    @p.get("/panel/vault")
    async def vault_page(rq: Rq) -> Response:
        return await screen(rq)

    @p.get("/panel/vault/new")
    async def vault_new(rq: Rq) -> Response:
        typ = rq.query("type")
        return await screen(rq, new_type=typ if typ in TYPES else "login")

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
        m = await meta(item) or await meta(item, trashed=True)
        if m is None:
            return p.message(rq, "vault.unknown", 404, back=PAGE)
        sweep()
        value = None
        sid = rq.query("shown")
        if sid:
            got = shown.pop((rq.owner.id_hash, sid), None)
            value = (got[1], got[2]) if got is not None else None
        return await screen(rq, selected=m, value=value, edit=rq.query("edit") == "1")

    @p.post("/panel/vault/{item}/show")
    async def vault_show(rq: Rq) -> Response:
        item, name = rq.path("item"), rq.field("field")
        m = await meta(item)
        vault = p.d.vault
        if m is None or vault is None:
            return p.go(PAGE)
        back = f"{PAGE}/{item}"
        session_hash = rq.owner.id_hash
        st = await status()
        if (st not in (None, "unavailable") and not st.locked and st.reveal_open
                and allows("vault.reveal")):
            # the owner's Permissions let values show without a factor (ADR 0101)
            try:
                if name == "#totp" and m.type == "totp":
                    got = await vault.totp_code(item, None)
                    return p.go(f"{back}?shown={stash_for(session_hash, '#totp', got.code)}")
                if name in m.fields:
                    value = await vault.decrypt_for_reveal(item, name, None)
                    return p.go(f"{back}?shown={stash_for(session_hash, name, value)}")
            except VaultError as exc:
                p.problem(session_hash, back, exc)
                return p.go(back, "vault_item_refused")
            return p.go(back)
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

        if allows("vault.write"):  # the owner's Permissions: no factor (ADR 0101)
            return p.go(await run(None))  # type: ignore[arg-type]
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

        if allows("vault.write"):  # into the vault trash; restorable (ADR 0101)
            return p.go(await run(None))  # type: ignore[arg-type]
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

    @p.post("/panel/vault/{item}/copy")
    async def vault_copy(rq: Rq) -> Response:
        """The Copy button (ADR 0101): the value goes to the page's script only, never into
        the page, and only when the owner's Permissions let values show without a factor;
        otherwise the answer says to use Show (which asks for the factor)."""
        from fastapi.responses import JSONResponse

        item, name = rq.path("item"), rq.field("field")
        m = await meta(item)
        vault = p.d.vault
        st = await status()
        if m is None or vault is None or (name not in m.fields and name != "#totp"):
            return JSONResponse({"ok": False}, 404, headers=p.headers)
        if (st in (None, "unavailable") or st.locked or not st.reveal_open
                or not allows("vault.reveal")):
            return JSONResponse({"ok": False, "factor": True}, 403, headers=p.headers)
        try:
            if name == "#totp":
                value = (await vault.totp_code(item, None)).code
            else:
                value = await vault.decrypt_for_reveal(item, name, None)
        except VaultError:
            return JSONResponse({"ok": False}, 409, headers=p.headers)
        return JSONResponse({"ok": True, "value": value}, headers=p.headers)
