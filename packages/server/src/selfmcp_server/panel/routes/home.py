"""Home: what needs the owner now, vault lock state, recent activity."""

from __future__ import annotations

from fastapi.responses import Response

from selfmcp_core.contracts.vault import VaultBadCredentials, VaultError, VaultRateLimited
from selfmcp_server.panel.core import Panel, Rq
from selfmcp_server.panel.data import inbox_data

NEEDS_OWNER = ("needs_config", "auth_required", "authenticating", "error", "degraded")


def add(p: Panel) -> None:
    async def vault_status() -> object | None:
        if p.d.vault is None:
            return None
        try:
            return await p.d.vault.status()
        except VaultError:
            return "unavailable"

    @p.get("/panel")
    async def home_bare(rq: Rq) -> Response:
        return p.go("/panel/")

    @p.get("/panel/")
    async def home(rq: Rq) -> Response:
        box = await inbox_data(p.d, previews=False)
        attention = []
        if p.d.connectors is not None:
            attention = [i for i in await p.d.connectors.registry.instances()
                         if i.state in NEEDS_OWNER]
        recent = list(await p.d.activity.recent(limit=5)) if p.d.activity else []
        awake = p.d.vault_awake.recent(5) if p.d.vault_awake is not None else []
        return p.page(rq, "home.html", section="home", title_key="home.title", box=box,
                      vault=await vault_status(), attention=attention, recent=recent,
                      awake=awake)

    @p.post("/panel/vault/unlock")
    async def unlock(rq: Rq) -> Response:
        # Reached only from Home in an owner session; never from a model-relayed link (S3).
        if p.d.vault is None:
            return p.go("/panel/", "vault_unavailable")
        try:
            await p.d.vault.unlock(password=rq.form.get("password", ""))
        except VaultBadCredentials:
            return p.go("/panel/", "vault_wrong")
        except VaultRateLimited:
            return p.go("/panel/", "vault_slow")
        except VaultError:
            return p.go("/panel/", "vault_unavailable")
        return p.go("/panel/", "vault_unlocked")

    @p.post("/panel/vault/lock")
    async def lock(rq: Rq) -> Response:
        if p.d.vault is None:
            return p.go("/panel/", "vault_unavailable")
        try:
            # offered after a revoke on the connections page (ARCH §6.3)
            await p.d.vault.lock("connection_revoked"
                                 if rq.field("reason") == "connection_revoked" else "manual")
        except VaultError:
            return p.go("/panel/", "vault_unavailable")
        return p.go("/panel/", "vault_locked")
