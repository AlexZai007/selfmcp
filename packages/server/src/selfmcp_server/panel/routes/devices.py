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

    def _entries(did: uuid.UUID) -> dict[str, Any]:
        store = p.d.local_entries
        return store.get(did) if store is not None else {}

    async def _moved(did: uuid.UUID) -> dict[str, tuple[str, str]]:
        """name -> (draft id, its status) for entries already moved and whose draft is
        still there; a rejected or expired draft lets the owner move it again."""
        store = p.d.local_entries
        mod = p.d.connectors
        review = mod.review if mod is not None else None
        if store is None or review is None:
            return {}
        out: dict[str, tuple[str, str]] = {}
        for name, draft_id in store.moved(did).items():
            try:
                d = await review.drafts.get(draft_id)
            except Exception:  # a broken draft store only hides the marker
                d = None
            if d is not None and d.status in ("pending", "approved"):
                out[name] = (draft_id, str(d.status))
        return out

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
                entries = _entries(d.id)
                moved = await _moved(d.id)
                local = [{"name": n, "movable": n in entries and n not in moved
                          and not entries[n].get("fixed"),
                          "fixed": bool(entries.get(n, {}).get("fixed")),
                          "draft": moved.get(n, (None, None))[0],
                          "moved": moved.get(n, (None, None))[1]}
                         for n in facts.get("local_mcps", [])]
                rows.append({
                    "d": d, "facts": {k: v for k, v in facts.items()
                                      if v and k != "local_mcps"},
                    "local": local,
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
        if p.d.local_entries is not None:  # its local MCP details are of no use any more
            p.d.local_entries.drop_device(did)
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

    @p.post("/panel/devices/{device_id}/local/{name}/move")
    async def move_local(rq: Rq) -> Response:
        """"Move to the server" (ADR 0085): the device's own entry (no values) goes
        through the normal paste -> review path, ignoring the keep-local signals. Nothing
        is installed here; the review screen asks for the passkey as for any draft."""
        from selfmcp_core.contracts.connectors import ConnectorError
        from selfmcp_server.devices.local_entries import snippet

        did, name = device_id(rq), rq.path("name")
        mod = p.d.connectors
        review = mod.review if mod is not None else None
        if p.d.devices is None or did is None or not safe_fact_value(name):
            return p.go(BACK, "local_gone")
        dev = await p.d.devices.get(did)
        if dev is None or dev.revoked or name not in dev.values("local_mcps"):
            return p.go(BACK, "local_gone")
        entry = _entries(did).get(name)
        if entry is None:
            return p.go(BACK, "local_gone")
        if entry.get("fixed"):
            return p.go(BACK, "local_stays")
        if review is None:
            return p.go(BACK, "local_failed")
        pending = (await _moved(did)).get(name)
        if pending is not None:  # already moved: no second draft
            if pending[1] == "pending":
                return p.go(f"/panel/connect/review/{pending[0]}")
            return p.go(BACK, "local_moved")
        try:
            made = await review.paste(snippet(name, entry), channel="owner",
                                      origin_label=f"device {dev.name}"[:80],
                                      to_server=True)
        except ConnectorError:
            return p.go(BACK, "local_failed")
        ready = [d for d in made if d.outcome == "draft"]
        if not ready:
            return p.go(BACK, "local_stays")
        if p.d.local_entries is not None:
            p.d.local_entries.mark_moved(did, name, ready[0].id)
        return p.go(f"/panel/connect/review/{ready[0].id}")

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
