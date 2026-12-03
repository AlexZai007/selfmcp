"""Devices: list, facts, rename, revoke, "lost device", register (ARCH §5.5)."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi.responses import Response

from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_core.contracts.devices import FACT_KEYS, FACT_STALE_DAYS, safe_fact_value
from selfmcp_core.contracts.vault import VaultError
from selfmcp_server.panel.core import Panel, Rq

BACK = "/panel/devices"
KINDS = ("computer", "account_surface", "cloud_session")


def add(p: Panel) -> None:
    def device_id(rq: Rq) -> uuid.UUID | None:
        try:
            return uuid.UUID(rq.path("device_id"))
        except ValueError:
            return None

    @p.get("/panel/devices")
    async def devices(rq: Rq) -> Response:
        reg = p.d.devices
        rows: list[dict[str, Any]] = []
        if reg is not None:
            conns: dict[uuid.UUID, list[Any]] = {}
            lister = getattr(reg, "connections", None)
            if lister is not None:
                for c in await lister():
                    if c.device_id is not None and not c.revoked:
                        conns.setdefault(c.device_id, []).append(c)
            now = p.d.clock.now()
            for d in await reg.list("owner", include_revoked=True):
                facts = {k: sorted(v for v in d.values(k) if safe_fact_value(v))
                         for k in FACT_KEYS}
                last = d.last_reported
                rows.append({
                    "d": d, "facts": {k: v for k, v in facts.items() if v},
                    "last": last.observed_at if last else None,
                    "stale": bool(last and (now - last.observed_at).days >= FACT_STALE_DAYS),
                    "connections": conns.get(d.id, [])})
        return p.page(rq, "devices.html", section="devices", title_key="devices.title",
                      rows=rows, kinds=KINDS, available=reg is not None)

    @p.post("/panel/devices/{device_id}/rename")
    async def rename(rq: Rq) -> Response:
        did, name = device_id(rq), rq.field("name")
        if p.d.devices is None or did is None or not name or len(name) > 60:
            return p.go(BACK, "device_bad_name")
        try:
            await p.d.devices.rename(did, name)
        except (ValueError, KeyError):
            return p.go(BACK, "device_bad_name")
        return p.go(BACK, "device_renamed")

    async def _revoke(did: uuid.UUID) -> bool:
        assert p.d.devices is not None
        try:
            await p.d.devices.revoke(did)
        except (ValueError, KeyError):
            return False
        return True

    @p.post("/panel/devices/{device_id}/revoke")
    async def revoke(rq: Rq) -> Response:
        did = device_id(rq)
        if p.d.devices is None or did is None or not await _revoke(did):
            return p.go(BACK, "device_gone")
        return p.go(BACK, "device_revoked")

    @p.post("/panel/devices/{device_id}/lost")
    async def lost(rq: Rq) -> Response:
        """Lost device = revoke its connections and lock the vault now (S6)."""
        did = device_id(rq)
        if p.d.devices is None or did is None or not await _revoke(did):
            return p.go(BACK, "device_gone")
        if p.d.vault is not None:
            try:
                await p.d.vault.lock("lost_device")
            except VaultError:
                return p.go(BACK, "device_lost_unlocked")
        return p.go(BACK, "device_lost")

    @p.post("/panel/devices/add")
    async def add_device(rq: Rq) -> Response:
        reg = p.d.devices
        name, kind = rq.field("name"), rq.field("kind") or "computer"
        if reg is None or not name or len(name) > 60 or kind not in KINDS:
            return p.go(BACK, "device_bad_name")

        async def run(token: ApprovalToken) -> str:
            try:
                await reg.add(principal_id="owner", name=name, kind=kind,  # type: ignore[arg-type]
                              approved_by=f"owner:panel:{token.method}")
            except (ValueError, KeyError):
                return BACK + "?m=device_bad_name"
            return BACK + "?m=device_added"

        return await p.confirm(rq, "device.register", f"new:{name}", back=BACK, run=run,
                               summary=p.t("confirm.device"),
                               details=[(p.t("confirm.d.name"), name)])
