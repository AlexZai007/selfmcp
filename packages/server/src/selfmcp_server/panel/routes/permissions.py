"""Permissions (ADR 0096): what the owner's AI does without asking. A preset (Full access,
Balanced, Strict), per-action overrides and per-MCP overrides for tools that change data
or send. Raising protection saves at once; lowering it asks for a passkey or a code
(``permissions.lower``). Showing vault values without a per-value approval is also a
vaultd setting (``reveal_open``): turning it on needs a factor vaultd verifies itself
(``vault.policy``); turning it off is free."""

from __future__ import annotations

import contextlib
from typing import Any

from fastapi.responses import Response

from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_core.contracts.vault import REVEAL_TARGET, VaultError
from selfmcp_server.panel.core import Panel, Rq

PAGE = "/panel/permissions"
CHOICES = ("allow", "ask")


def add(p: Panel) -> None:
    from selfmcp_server.modules.permissions import EFFECT_KEYS, KEYS, PRESETS, Policy, lowers

    async def vault_open() -> bool | None:
        if p.d.vault is None:
            return None
        try:
            return bool(getattr(await p.d.vault.status(), "reveal_open", False))
        except VaultError:
            return None

    async def instances() -> list[Any]:
        mod = p.d.connectors
        if mod is None:
            return []
        return [i for i in await mod.registry.instances() if i.state != "removed"]

    @p.get("/panel/permissions")
    async def page(rq: Rq) -> Response:
        perms = p.d.permissions
        if perms is None:
            return p.message(rq, "permissions.unavailable", 503)
        pol = perms.get()
        insts = await instances()
        rows = [{"key": k, "id": k.replace(".", "_"), "choice": pol.choice(k),
                 "own": pol.overrides.get(k, ""), "preset": PRESETS[pol.preset][k]}
                for k in KEYS]
        mcps = [{"i": i, "own": dict(pol.mcp.get(i.id) or {}),
                 "eff": {e: pol.effect_choice(e, i.id) for e in EFFECT_KEYS}} for i in insts]
        return p.page(rq, "permissions.html", section="permissions",
                      title_key="permissions.title", pol=pol, rows=rows, mcps=mcps,
                      presets=tuple(PRESETS), effects=tuple(EFFECT_KEYS),
                      vault_open=await vault_open())

    def from_form(rq: Rq, ids: list[str]) -> Any:
        preset = rq.field("preset")
        if preset not in PRESETS:
            return None
        overrides = {k: rq.field("key." + k) for k in KEYS
                     if rq.field("key." + k) in CHOICES}
        mcp: dict[str, dict[str, str]] = {}
        for iid in ids:
            own = {e: rq.field(f"mcp.{iid}.{e}") for e in EFFECT_KEYS
                   if rq.field(f"mcp.{iid}.{e}") in CHOICES}
            if own:
                mcp[iid] = own
        return Policy(preset, overrides, mcp)  # type: ignore[arg-type]

    @p.post("/panel/permissions")
    async def save(rq: Rq) -> Response:
        perms = p.d.permissions
        if perms is None:
            return p.go(PAGE)
        old = perms.get()
        new = from_form(rq, [i.id for i in await instances()])
        if new is None:
            return p.go(PAGE, "perm_bad")

        async def apply(_token: ApprovalToken | None = None) -> str:
            perms.set(new)
            if new.choice("vault.reveal") == "ask" and p.d.vault is not None:
                with contextlib.suppress(VaultError):  # less exposure: no factor needed
                    await p.d.vault.set_policy(reveal_open=False)
            if new.choice("vault.reveal") == "allow" and await vault_open() is False:
                return PAGE + "?m=perm_saved_vault"
            return PAGE + "?m=perm_saved"

        less = lowers(old, new)
        if not less:
            return p.go(await apply())
        return await p.confirm(
            rq, "permissions.lower", "policy", back=PAGE, run=apply,
            summary=p.t("confirm.perm_lower"),
            details=[(p.t("permissions.preset"), p.t("permissions.preset_" + new.preset)),
                     (p.t("permissions.now_allowed"), ", ".join(less))])

    @p.post("/panel/permissions/vault")
    async def vault_reveal_open(rq: Rq) -> Response:
        """Let vaultd show values without a per-value approval while it is unlocked."""
        vault = p.d.vault
        if vault is None:
            return p.go(PAGE, "vault_unavailable")
        if rq.field("open") != "1":
            try:
                await vault.set_policy(reveal_open=False)
            except VaultError:
                return p.go(PAGE, "vault_unavailable")
            return p.go(PAGE, "perm_vault_closed")

        async def run(token: ApprovalToken) -> str:
            try:
                await vault.set_policy(reveal_open=True, approval=token)
            except VaultError:
                return PAGE + "?m=vault_wrong"
            return PAGE + "?m=perm_vault_open"

        return await p.confirm(rq, "vault.policy", REVEAL_TARGET, back=PAGE, run=run,
                               consume=False, summary=p.t("confirm.perm_vault_open"))
