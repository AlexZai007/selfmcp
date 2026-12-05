"""Home: a dashboard (ADR 0101). Calls over 7 or 30 days, top MCPs, what needs the
owner (approvals, MCPs in trouble, errors), devices online, vault, notes. Every card
links to its section; a missing backend makes its card say so, never the page fail."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, time, timedelta
from typing import Any

from fastapi.responses import Response

from selfmcp_core.contracts.vault import VaultBadCredentials, VaultError, VaultRateLimited
from selfmcp_server.panel import charts
from selfmcp_server.panel.core import Panel, Rq
from selfmcp_server.panel.data import inbox_data

log = logging.getLogger("selfmcp.panel")
NEEDS_OWNER = ("needs_config", "auth_required", "authenticating", "error", "degraded")
SPANS = (7, 30)
ONLINE = timedelta(minutes=15)


def day_start(now: datetime, days: int) -> datetime:
    return datetime.combine(now.date() - timedelta(days=days - 1), time.min, tzinfo=UTC)


async def _quiet(coro: Any, default: Any = None) -> Any:
    try:
        return await coro
    except Exception as exc:  # one broken backend blanks one card, not the page
        log.warning("home card failed", extra={"fields": {
            "event": "panel_section_failed", "module": "panel", "error": type(exc).__name__}})
        return default


async def usage_block(p: Panel, span: int) -> dict[str, Any] | None:
    """Calls over ``span`` days with the period before for comparison."""
    fn = getattr(p.d.activity, "usage", None)
    if fn is None:
        return None
    now = p.d.clock.now()
    since = day_start(now, span)
    use = await _quiet(fn(since, span))
    if use is None:
        return None
    prev_total = None
    stats = getattr(p.d.activity, "stats", None)
    if stats is not None:
        both = await _quiet(stats(since - timedelta(days=span)))
        if both is not None:
            prev_total = max(int(both.total) - int(use["total"]), 0)
    days = [d for d, _, _ in use["days"]]
    chart = charts.time_chart(days, [
        charts.Series("calls", p.t("chart.calls"), [n for _, n, _ in use["days"]]),
        charts.Series("errors", p.t("chart.errors"), [e for _, _, e in use["days"]], "err"),
    ])
    delta = None
    if prev_total:
        delta = round((use["total"] - prev_total) / prev_total * 100)
    return {**use, "chart": chart, "prev_total": prev_total, "delta": delta}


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

    async def instances() -> list[Any]:
        if p.d.connectors is None:
            return []
        got = await _quiet(p.d.connectors.registry.instances(), [])
        return [i for i in got if i.state != "removed"]

    async def devices_block() -> dict[str, Any] | None:
        if p.d.devices is None:
            return None
        devs = await _quiet(p.d.devices.list("owner"), None)
        if devs is None:
            return None
        seen: dict[str, datetime] = {}
        if p.d.connections is not None:
            for c in await _quiet(p.d.connections.list(), []):
                if c.device_id is None or c.revoked_at is not None or c.last_used_at is None:
                    continue
                k = str(c.device_id)
                if k not in seen or c.last_used_at > seen[k]:
                    seen[k] = c.last_used_at
        now = p.d.clock.now()
        rows = []
        for d in devs:
            if d.revoked:
                continue
            last = seen.get(str(d.id))
            rows.append({"d": d, "last": last,
                         "online": last is not None and now - last <= ONLINE})
        rows.sort(key=lambda r: (not r["online"], -(r["last"].timestamp()
                                                     if r["last"] else 0)))
        return {"rows": rows[:6], "online": sum(r["online"] for r in rows),
                "total": len(rows)}

    async def notes_block() -> dict[str, Any] | None:
        get = p.d.notes
        svc = get() if callable(get) else None
        if svc is None:
            return None
        from selfmcp_server.modules.notes_web.owner_ops import count_notes

        n = await _quiet(asyncio.to_thread(count_notes, svc.s.root), None)
        recent = await _quiet(svc.recent(5), [])
        return {"count": n, "recent": recent}

    @p.get("/panel/")
    async def home(rq: Rq) -> Response:
        span = 30 if rq.query("span") == "30" else 7
        box = await inbox_data(p.d, previews=False)
        insts = await instances()
        attention = [i for i in insts if i.state in NEEDS_OWNER]
        use = await usage_block(p, span)
        by_id = {}
        for i in insts:  # the call log names an MCP by instance id, prefix or package
            by_id[i.id] = i
            by_id.setdefault(i.ns, i)
            by_id.setdefault(i.connector_id, i)
        top = []
        if use:
            merged: dict[str, list[Any]] = {}
            for up, n in use["top_upstreams"]:
                i = by_id.get(up)
                key = i.id if i is not None else up
                name = i.title if i else (p.t("home.builtin", name=up[8:])
                                          if up.startswith("builtin_") else up)
                row = merged.setdefault(key, [name, 0, f"/panel/mcp/{i.id}" if i else None])
                row[1] += n
            ranked = sorted(merged.values(), key=lambda r: -r[1])[:6]
            top = charts.bars([(r[0], r[1]) for r in ranked], href=[r[2] for r in ranked])
        failing = [e for e in (use["top_tools"] if use else []) if e["errors"]][:5]
        awake = p.d.vault_awake.recent(5) if p.d.vault_awake is not None else []
        return p.page(rq, "home.html", section="home", title_key="home.title", box=box,
                      vault=await vault_status(), attention=attention, use=use,
                      span=span, spans=SPANS, top=top, failing=failing,
                      n_mcp=len(insts), devices=await devices_block(),
                      notes=await notes_block(), awake=awake)

    def back(rq: Rq) -> str:
        return "/panel/vault" if rq.field("back") == "/panel/vault" else "/panel/"

    @p.post("/panel/vault/unlock")
    async def unlock(rq: Rq) -> Response:
        # Reached only from Home or the Vault screen in an owner session; never from a
        # model-relayed link (S3).
        to = back(rq)
        if p.d.vault is None:
            return p.go(to, "vault_unavailable")
        try:
            await p.d.vault.unlock(password=rq.form.get("password", ""))
        except VaultBadCredentials:
            return p.go(to, "vault_wrong")
        except VaultRateLimited:
            return p.go(to, "vault_slow")
        except VaultError:
            return p.go(to, "vault_unavailable")
        return p.go(to, "vault_unlocked")

    @p.post("/panel/vault/lock")
    async def lock(rq: Rq) -> Response:
        to = back(rq)
        if p.d.vault is None:
            return p.go(to, "vault_unavailable")
        try:
            # offered after a revoke on the connections page (ARCH §6.3)
            await p.d.vault.lock("connection_revoked"
                                 if rq.field("reason") == "connection_revoked" else "manual")
        except VaultError:
            return p.go(to, "vault_unavailable")
        return p.go(to, "vault_locked")
