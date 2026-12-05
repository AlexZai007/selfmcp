"""Security: the owner's passkeys (Touch ID, Face ID, a phone) and the authenticator code
for vault actions (ADR 0095).

* Add a passkey: the browser creates it for this server (WebAuthn registration), the app
  verifies it, then vaultd pins it. The first key needs the vault password (vaultd's rule);
  a later key takes the vault password or a ``passkey.add`` approval by a key already
  pinned, which vaultd verifies.
* Rename is cosmetic. Remove takes the vault password or a ``passkey.remove`` approval.
* Codes for vault actions: vaultd checks a typed code against its own copy of the
  authenticator secret (ARCH §6.4). Copying the owner's sign-in authenticator secret into
  vaultd (``totp_set``) takes the vault password and a current code; from then on the
  approval page offers "type a code" for ``vault.reveal`` / ``vault.totp``. Actions of
  ARCH §5.4 stay passkey-only (``require_passkey`` in their routes).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi.responses import Response

from selfmcp_core.contracts.approvals import (
    ApprovalRejected,
    ApprovalTarget,
    ApprovalToken,
    b64url_decode,
)
from selfmcp_core.contracts.secrets import SecretError
from selfmcp_core.contracts.vault import (
    VaultBadCredentials,
    VaultError,
    VaultInvalidParams,
)
from selfmcp_server.panel.core import Panel, Rq

PAGE = "/panel/advanced/security"


def add(p: Panel) -> None:
    def keys() -> Any:
        return p.d.passkeys

    async def vault_status() -> Any:
        if p.d.vault is None:
            return None
        try:
            return await p.d.vault.status()
        except VaultError:
            return None

    async def unlocked(password: str | None) -> None:
        """vaultd changes factors only while unlocked; the owner typed the vault password
        anyway, so a locked vault is unlocked with it first (live finding, ADR 0095)."""
        if not password or p.d.vault is None:
            return
        st = await vault_status()
        if st is not None and st.locked:
            await p.d.vault.unlock(password=password)

    @p.get(PAGE)
    async def page(rq: Rq) -> Response:
        pk = keys()
        rows: list[Any] = []
        options, state = "", ""
        if pk is not None:
            rows = list(await pk.list(rq.owner.owner_id))
            try:
                opts, state = await pk.registration_options(rq.owner.owner_id, "owner")
                options = json.dumps(opts)
            except Exception:  # at most 10 keys: the list says why there is no button
                options, state = "", ""
        vault = await vault_status()
        return p.page(rq, "security.html", section="advanced", title_key="security.title",
                      available=pk is not None, rows=rows, options=options, state=state,
                      vault=vault, first=vault is not None and vault.passkeys == 0,
                      totp_ready=p.d.owner_totp is not None)

    def cred_id(rq: Rq) -> bytes | None:
        try:
            raw = b64url_decode(rq.path("cid"))
        except ValueError:
            return None
        return raw if 0 < len(raw) <= 1024 else None

    @p.post(PAGE + "/passkeys")
    async def add_key(rq: Rq) -> Response:
        from selfmcp_server.auth.passkeys import PasskeyError

        pk = keys()
        if pk is None:
            return p.go(PAGE, "passkey_failed")
        try:
            cred = json.loads(rq.field("credential") or "null")
            if not isinstance(cred, dict):
                raise ValueError("no credential")
            new = await pk.verify_registration(cred, rq.field("state"))
        except (ValueError, PasskeyError):
            return p.go(PAGE, "passkey_failed")
        if str(new.owner_id) != str(rq.owner.owner_id):
            return p.go(PAGE, "passkey_failed")
        label = rq.field("label")[:60] or None
        carrier = pk.new_state(new)  # public data only; signed, 5 minutes

        async def pin(token: ApprovalToken | None = None, password: str | None = None) -> str:
            try:
                await unlocked(password)
                await pk.add(pk.new_from_state(carrier), label=label, password=password,
                             approval=token)
            except (VaultBadCredentials, ApprovalRejected):
                return PAGE + "?m=vault_wrong"
            except (SecretError, PasskeyError):
                return PAGE + "?m=passkey_failed"
            return PAGE + "?m=passkey_added"

        typed = rq.form.get("password", "")
        if typed:  # the vault password: vaultd checks it
            return p.go(await pin(password=typed))
        vault = await vault_status()
        if vault is None:
            if p.d.vault is None and not list(await pk.list(rq.owner.owner_id)):
                # no vault in this deployment: the signed-in owner registers the first
                # key; every later one needs an approval by a key already registered
                return p.go(await pin())
        elif vault.passkeys == 0:
            return p.go(PAGE, "passkey_needs_password")
        return await p.confirm(
            rq, "passkey.add", ApprovalTarget(new.id), back=PAGE, run=pin, consume=False,
            summary=p.t("confirm.passkey_add"),
            details=[(p.t("security.label"), label or p.t("security.default_label"))])

    @p.post(PAGE + "/passkeys/{cid}/rename")
    async def rename(rq: Rq) -> Response:
        pk, cid = keys(), cred_id(rq)
        if pk is None or cid is None or not await pk.rename(cid, rq.field("label")):
            return p.go(PAGE, "passkey_failed")
        return p.go(PAGE, "passkey_renamed")

    @p.post(PAGE + "/passkeys/{cid}/revoke")
    async def revoke(rq: Rq) -> Response:
        pk, cid = keys(), cred_id(rq)
        if pk is None or cid is None:
            return p.go(PAGE, "passkey_failed")
        mine = {r.credential_id: r for r in await pk.list(rq.owner.owner_id)}
        if cid not in mine:
            return p.go(PAGE, "passkey_failed")

        async def remove(token: ApprovalToken | None = None,
                         password: str | None = None) -> str:
            try:
                await unlocked(password)
                ok = await pk.revoke(cid, password=password, approval=token)
            except (VaultBadCredentials, ApprovalRejected):
                return PAGE + "?m=vault_wrong"
            except SecretError:
                return PAGE + "?m=passkey_failed"
            return PAGE + ("?m=passkey_removed" if ok else "?m=passkey_failed")

        typed = rq.form.get("password", "")
        if typed or p.d.vault is None:
            return p.go(await remove(password=typed or None))
        return await p.confirm(
            rq, "passkey.remove", ApprovalTarget(rq.path("cid")), back=PAGE, run=remove,
            consume=False, summary=p.t("confirm.passkey_remove"),
            details=[(p.t("security.label"), mine[cid].label)])

    @p.post(PAGE + "/vault-totp")
    async def vault_totp(rq: Rq) -> Response:
        """Copy the sign-in authenticator secret into vaultd (``totp_set``)."""
        if p.d.vault is None or p.d.owner_totp is None:
            return p.go(PAGE, "totp_failed")
        password = rq.form.get("password", "")
        code = rq.field("code").replace(" ", "")
        if not password or not code.isdigit():
            return p.go(PAGE, "totp_failed")
        secret = await p.d.owner_totp()
        if not secret:
            return p.go(PAGE, "totp_failed")
        try:
            await unlocked(password)
            await p.d.vault.totp_set(secret, code, password=password)
        except VaultBadCredentials:
            return p.go(PAGE, "vault_wrong")
        except VaultInvalidParams:
            return p.go(PAGE, "totp_wrong_code")
        except SecretError:
            return p.go(PAGE, "totp_failed")
        return p.go(PAGE, "totp_on")
