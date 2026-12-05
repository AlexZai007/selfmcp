"""MCP: one screen for everything connected (ADR 0096). The list of installed MCPs (cards),
local-only MCPs recorded on devices, a detail page per MCP (what it is, where it comes
from, how it runs, its secrets, tools and usage) with Restart / Stop / Remove. Adding an
MCP lives on ``/panel/mcp/add`` (``routes.connect``); the old Connect and Services URLs
redirect here."""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import Any

from fastapi.responses import Response

from selfmcp_core.connectors import runconf as RC
from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_core.contracts.connectors import ConnectorError
from selfmcp_core.contracts.devices import safe_fact_value
from selfmcp_server.modules.permissions.access import device_key
from selfmcp_server.panel import charts, mcpinfo
from selfmcp_server.panel.access_ui import MODES, apply_form
from selfmcp_server.panel.core import Panel, Rq

log = logging.getLogger("selfmcp.panel")
LIST = "/panel/mcp"
SETUP_STATES = ("needs_config", "authenticating", "auth_required")
CHART_W, CHART_H = 600, 120
TOOL_GROUPS = ("read", "write", "send")
TOOLS_SHOWN = 10  # rows per effect group before "show more" (ADR 0098)
# ADR 0101: every MCP is a hub with tabs; forms send the owner back to their own tab
HUB_TABS = ("overview", "tools", "inbox", "access", "settings", "logs")
LOG_PAGE = 50


async def _tools_by_upstream(p: Panel) -> dict[str, list[Any]]:
    store = p.d.catalog_store
    out: dict[str, list[Any]] = {}
    active = getattr(store, "active", None)
    if active is None:
        return out
    try:
        for e in await active():
            out.setdefault(e.upstream_id, []).append(e)
    except Exception:  # a broken catalog only hides the counts
        log.warning("catalog unavailable for the MCP screen")
    return out


def usage_charts(p: Panel, usage: dict[str, Any]) -> dict[str, Any]:
    """Calls with errors, and the average time per day (two charts: one axis each)."""
    days = [d for d, _, _ in usage["days"]]
    calls = charts.time_chart(days, [
        charts.Series("calls", p.t("chart.calls"), [n for _, n, _ in usage["days"]]),
        charts.Series("errors", p.t("chart.errors"), [e for _, _, e in usage["days"]], "err")])
    lat = usage.get("latency") or [(d, 0) for d in days]
    latency = charts.time_chart(days, [charts.Series(
        "latency", p.t("chart.latency"), [ms for _, ms in lat])], unit=" ms", h=160)
    return {"calls": calls, "latency": latency}


def chart(days: list[tuple[Any, int, int]]) -> dict[str, Any]:
    """Bars for an inline SVG: calls per day, errors stacked on top in another colour."""
    top = max([n for _, n, _ in days] or [0]) or 1
    width = CHART_W / max(len(days), 1)
    bars = []
    for i, (day, n, bad) in enumerate(days):
        h = round(n / top * (CHART_H - 4), 1)
        eh = round(bad / top * (CHART_H - 4), 1)
        bars.append({"x": round(i * width + 1, 1), "w": round(max(width - 2, 1), 1),
                     "y": round(CHART_H - h, 1), "h": h, "ey": round(CHART_H - eh, 1),
                     "eh": eh, "day": day.isoformat(), "n": n, "bad": bad})
    return {"w": CHART_W, "h": CHART_H, "bars": bars, "top": top}


SPARK_W, SPARK_H, SPARK_DAYS = 96, 24, 14


def spark(days: list[tuple[Any, int, int]]) -> dict[str, Any]:
    """A small line sparkline (ADR 0101 replaces the 0099 bars): calls per day as a 1.5 px
    line with a light wash, a dot on the last day; errors are counted beside it."""
    vals = [n for _, n, _ in days]
    top = max(vals or [0]) or 1
    n = len(vals)
    pts = [(round(1 + (SPARK_W - 2) * i / max(n - 1, 1), 1),
            round(SPARK_H - 2 - (v / top) * (SPARK_H - 5), 1)) for i, v in enumerate(vals)]
    line = "M" + " L".join(f"{x},{y}" for x, y in pts) if pts else ""
    area = f"{line} L{pts[-1][0]},{SPARK_H} L{pts[0][0]},{SPARK_H} Z" if pts else ""
    return {"w": SPARK_W, "h": SPARK_H, "line": line, "area": area,
            "last": pts[-1] if pts else None, "total": sum(vals)}


def add(p: Panel) -> None:
    def registry() -> Any:
        mod = p.d.connectors
        return mod.registry if mod is not None else None

    @p.get("/panel/setup")
    async def old_setup(rq: Rq) -> Response:
        return p.go(LIST + ("?m=" + rq.query("m") if rq.query("m") else ""))

    @p.get("/panel/mcp")
    async def mcp_list(rq: Rq) -> Response:
        reg = registry()
        cards: list[dict[str, Any]] = []
        if reg is not None:
            tools = await _tools_by_upstream(p)
            calls: dict[str, int] = {}
            counter = getattr(p.d.activity, "calls_by_upstream", None)
            if counter is not None:
                try:
                    calls = await counter(p.d.clock.now() - timedelta(days=7))
                except Exception:
                    calls = {}
            for i in await reg.instances():
                if i.state == "removed":
                    continue
                conn = await reg.connector(i.connector_id)
                mj = conn.manifest_json if conn is not None else {}
                tool_names = [e.exposed_name for e in tools.get(i.id, [])]
                use = None
                usage_fn = getattr(p.d.activity, "upstream_usage", None)
                if usage_fn is not None:
                    try:
                        use = await usage_fn((i.id, i.ns), p.d.clock.now()
                                             - timedelta(days=SPARK_DAYS - 1))
                    except Exception:
                        use = None
                cards.append({
                    "spark": spark(use["days"][:SPARK_DAYS]) if use else None,
                    "errors": int(use.get("errors", 0)) if use else 0,
                    "nkeys": len(mcpinfo.slots_of(mj)),
                    "runs": mcpinfo.runs_of(mj),
                    "i": i, "initial": (i.title or i.ns or "?").lstrip("@")[:1].upper(),
                    "about": mcpinfo.describe(mj, tool_names, i.ns),
                    "source": mcpinfo.source_of(mj), "setup": i.state in SETUP_STATES,
                    "tools": len(tools.get(i.id, [])),
                    "calls": calls.get(i.id, 0) + calls.get(i.ns, 0)})
        local: list[dict[str, Any]] = []
        store, devs = p.d.local_entries, p.d.devices
        if devs is not None:
            # what each device reports (``local_mcps`` facts, ADR 0098) plus what the
            # installer recorded about how it runs them (ADR 0085)
            try:
                for d in await devs.list("owner"):
                    names = {v for v in d.values("local_mcps") if safe_fact_value(v)}
                    if store is not None:
                        names |= set(store.get(d.id))
                    local += [{"name": n, "device": d.name} for n in sorted(names)]
            except Exception:
                local = []
        return p.page(rq, "mcp_list.html", section="mcp", title_key="mcp.title",
                      cards=cards, local=local, available=reg is not None)

    async def detail(iid: str) -> dict[str, Any] | None:
        reg = registry()
        if reg is None:
            return None
        inst = await reg.instance(iid)
        if inst is None or inst.state == "removed":
            return None
        conn = await reg.connector(inst.connector_id)
        mj = conn.manifest_json if conn is not None else {}
        audit = list(await reg.store.audit_rows(upstream_id=iid))
        added = [a.ts for a in audit if a.action == "instance.added" and a.ts]
        changed = [a.ts for a in audit if a.ts]
        try:
            bound = sorted(await reg.bound_slots(iid))
        except Exception:
            bound = []
        items: list[Any] = []
        if p.d.vault is not None:
            try:
                items = list(await p.d.vault.list_meta(upstream_id=iid))
            except Exception:
                items = []
        tools = sorted((await _tools_by_upstream(p)).get(iid, []),
                       key=lambda e: e.exposed_name)
        usage = None
        fn = getattr(p.d.activity, "upstream_usage", None)
        if fn is not None:
            try:
                usage = await fn((iid, inst.ns), p.d.clock.now() - timedelta(days=29))
            except Exception:
                usage = None
        pending = []
        if conn is not None:
            pending = [u for u in await reg.store.updates(connector_id=conn.id)
                       if u.status == "pending"]
        sink = None
        notify = getattr(p.d.connectors, "notify", None)
        if notify is not None:
            sink = {o["instance"]: o for o in await notify.options()}.get(iid)
        from selfmcp_server.connectors.front import ConnectorFront

        why = ConnectorFront(p.d.connectors).not_running(inst, conn) \
            if p.d.connectors is not None else None
        devices: list[tuple[str, str]] = []
        dev_modes: dict[str, str] = {}
        if p.d.devices is not None and p.d.access is not None:
            try:
                for dv in await p.d.devices.list("owner"):
                    devices.append((str(dv.id), dv.name))
                    mode = p.d.access.of(device_key(dv.id)).get(iid)
                    if mode:
                        dev_modes[str(dv.id)] = mode
            except Exception:
                devices = []
        run: dict[str, Any] | None = None
        data_bytes: int | None = None
        missing: list[str] = []
        if p.d.connectors is not None and conn is not None:
            rs = p.d.connectors.run_settings
            try:
                run = await rs.view(iid)
                missing = rs.missing(await rs.conf(iid), frozenset(bound))
            except Exception:
                run = None
            if run and run["runner"]:
                data_bytes = await rs.data_usage(iid)
        groups = {eff: [e for e in tools if (e.effect if e.effect in TOOL_GROUPS else "unknown")
                        == eff] for eff in (*TOOL_GROUPS, "unknown")}
        return {"inst": inst, "conn": conn, "mj": mj,
                "about": mcpinfo.describe(mj, [e.exposed_name for e in tools], inst.ns),
                "groups": [(eff, rows) for eff, rows in groups.items() if rows],
                "shown": TOOLS_SHOWN,
                "source": mcpinfo.source_of(mj), "links": mcpinfo.links_of(mj),
                "runs": mcpinfo.runs_of(mj), "slots": mcpinfo.slots_of(mj), "bound": bound,
                "envs": mcpinfo.env_of(mj),
                "items": items, "tools": tools, "usage": usage,
                "chart": usage_charts(p, usage) if usage else None,
                "split": charts.split([("ok", "ok", usage["total"] - usage["errors"]),
                                       ("errors", "err", usage["errors"])]) if usage else [],
                "top_tools": charts.bars([(r["tool"], r["calls"]) for r in
                                          usage["top_tools"][:8]]) if usage else [],
                "installed_at": added[0] if added else None,
                "changed_at": changed[-1] if changed else None,
                "digest": mcpinfo.short_digest(conn.artifact_digest if conn else None),
                "update": bool(pending), "why": why, "sink": sink,
                "setup": inst.state in SETUP_STATES,
                "multiple": mj.get("instances") == "multiple",
                "devices": devices, "dev_modes": dev_modes, "modes": MODES,
                "run": run, "data_bytes": data_bytes, "missing": missing,
                "data_dir": RC.DATA_DIR, "files_dir": RC.FILES_DIR}

    async def inbox_for(iid: str, d: dict[str, Any]) -> dict[str, Any]:
        """What waits for the owner about this one MCP (ADR 0101): drafts it made, its
        update and effects review, notices about it, and what keeps it from running."""
        from selfmcp_server.panel.data import inbox_data

        box = await inbox_data(p.d)
        inst = d["inst"]
        ids = {iid, inst.ns}
        drafts = [c for c in box.drafts if getattr(c.draft, "upstream_id", None) in ids]
        updates = [u for u in box.updates if u.connector_id == inst.connector_id]
        effects = [e for e in box.effects if e.connector_id == inst.connector_id]
        notices = [n for n in box.notices if getattr(n, "upstream_id", None) in ids]
        problems = []
        if inst.last_error:
            problems.append(("last_error", inst.last_error))
        if d["why"]:
            problems.append(("not_running", d["why"]))
        if d["missing"]:
            problems.append(("missing", ", ".join(d["missing"])))
        if d["setup"]:
            problems.append(("needs_setup", ""))
        n = len(drafts) + len(updates) + len(effects) + len(notices) + len(problems)
        return {"drafts": drafts, "updates": updates, "effects": effects,
                "notices": notices, "problems": problems, "n": n}

    async def hub(rq: Rq, tab: str) -> Response:
        iid = rq.path("iid")
        d = await detail(iid)
        if d is None:
            return p.message(rq, "setup.unknown", 404, back=LIST)
        extra: dict[str, Any] = {}
        box = await inbox_for(iid, d)
        if tab == "logs":
            rows: list[Any] = []
            before = None
            raw = rq.query("before")
            if raw:
                from datetime import datetime

                try:
                    before = datetime.fromisoformat(raw)
                except ValueError:
                    before = None
            if p.d.activity is not None:
                try:
                    rows = list(await p.d.activity.recent(
                        limit=LOG_PAGE, before=before, upstreams=[iid, d["inst"].ns]))
                except TypeError:  # an activity source without the filter
                    rows = []
            extra = {"rows": rows, "more": len(rows) == LOG_PAGE}
        return p.page(rq, "mcp_hub.html", section="mcp", title_key="mcp.detail_title",
                      iid=iid, tab=tab, tabs=HUB_TABS, box=box, **d, **extra)

    @p.get("/panel/mcp/{iid}")
    async def mcp_detail(rq: Rq) -> Response:
        return await hub(rq, "overview")

    for _tab in HUB_TABS[1:]:
        def _bind(tab: str) -> None:
            async def handler(rq: Rq) -> Response:
                return await hub(rq, tab)

            p.get(f"/panel/mcp/{{iid}}/{tab}")(handler)

        _bind(_tab)

    @p.post("/panel/mcp/{iid}/run")
    async def mcp_run(rq: Rq) -> Response:
        """Restart and Stop: the owner's session is enough (nothing widens)."""
        iid, action = rq.path("iid"), rq.field("action")
        reg = registry()
        if reg is None or await detail(iid) is None or action not in ("restart", "stop"):
            return p.go(LIST)
        try:
            if action == "restart":
                await reg.restart(iid, actor="owner:panel")
            else:
                await reg.stop(iid, actor="owner:panel")
        except ConnectorError as exc:
            p.problem(rq.owner.id_hash, f"{LIST}/{iid}", exc)
            return p.go(f"{LIST}/{iid}", "mcp_run_failed")
        return p.go(f"{LIST}/{iid}", "mcp_restarted" if action == "restart" else "mcp_stopped")

    @p.post("/panel/mcp/{iid}/access")
    async def mcp_access(rq: Rq) -> Response:
        """Which devices may use this MCP (ADR 0099); the owner's session is enough."""
        iid = rq.path("iid")
        d = await detail(iid)
        if d is None or p.d.access is None:
            return p.go(LIST)
        targets = {key: f"{device_key(key)}|{iid}" for key, _ in d["devices"]}
        apply_form(p.d.access, rq.form, targets)
        return p.go(f"{LIST}/{iid}/access", "access_saved")

    @p.post("/panel/mcp/{iid}/remove")
    async def mcp_remove(rq: Rq) -> Response:
        iid = rq.path("iid")
        reg = registry()
        d = await detail(iid)
        if reg is None or d is None:
            return p.go(LIST)

        session_hash = rq.owner.id_hash

        async def run(token: ApprovalToken) -> str:
            try:
                await reg.remove(iid, actor=f"owner:{token.method}")
            except ConnectorError as exc:
                p.problem(session_hash, f"{LIST}/{iid}", exc)
                return f"{LIST}/{iid}?m=mcp_remove_failed"
            return LIST + "?m=mcp_removed"

        return await p.confirm(
            rq, "connector.remove", iid, back=f"{LIST}/{iid}/settings", run=run,
            summary=p.t("confirm.remove_mcp"),
            details=[(p.t("confirm.d.service"), d["inst"].title),
                     (p.t("mcp.slots"), ", ".join(d["bound"] or d["slots"]) or "-")])

    async def restart_after_change(iid: str) -> None:
        """Settings changed: a configured MCP restarts, one waiting for setup is marked
        configured (its runner starts on the next call)."""
        reg = registry()
        inst = await reg.instance(iid)
        if inst is not None and inst.state == "needs_config":
            await reg.mark_configured(iid)
        elif inst is not None and inst.state != "stopped":
            await reg.restart(iid, actor="owner:panel")

    @p.post("/panel/mcp/{iid}/network")
    async def mcp_network(rq: Rq) -> Response:
        """Network access: owner session only (the egress proxy still blocks private
        ranges and the server's own services whatever is chosen)."""
        iid, egress = rq.path("iid"), rq.field("egress")
        reg = registry()
        page = f"{LIST}/{iid}/settings"
        if reg is None or await detail(iid) is None:
            return p.go(LIST)
        if egress not in ("none", "public", "allow"):
            return p.go(page, "mcp_bad")
        hosts = [h.strip() for h in rq.field("hosts").splitlines() if h.strip()][:50]
        set_network = getattr(reg, "set_network", None)
        if set_network is None:
            return p.go(page, "mcp_run_failed")
        try:
            await set_network(iid, egress=egress, hosts=hosts, actor="owner")
            await restart_after_change(iid)
        except ConnectorError as exc:
            p.problem(rq.owner.id_hash, page, exc)
            return p.go(page, "mcp_bad")
        return p.go(page, "mcp_saved")

    @p.post("/panel/mcp/{iid}/secret")
    async def mcp_secret(rq: Rq) -> Response:
        """Add or replace an environment variable secret: the value goes to the vault
        bound to this MCP and is never echoed back."""
        from selfmcp_core.contracts.secrets import SecretError

        iid = rq.path("iid")
        name = rq.field("name").strip().upper()
        value = str(rq.form.get("value", ""))
        mod = p.d.connectors
        page = f"{LIST}/{iid}/settings"
        if mod is None or await detail(iid) is None:
            return p.go(LIST)
        add_env = getattr(mod.registry, "add_env_secret", None)
        if not name or not value or add_env is None or mod.secrets is None:
            return p.go(page, "mcp_bad")
        try:
            slot = await add_env(iid, name, actor="owner")
            await mod.secrets.bind_input(iid, slot, value)
            await restart_after_change(iid)
        except (ConnectorError, SecretError) as exc:
            p.problem(rq.owner.id_hash, page, exc)
            return p.go(page, "mcp_bad")
        return p.go(page, "mcp_secret_saved")


    # ---- run settings: args, env, files, data folder, copies (ADR 0100)
    async def change_run(rq: Rq, change: Any, ok: str = "mcp_saved") -> Response:
        iid = rq.path("iid")
        page = f"{LIST}/{iid}/settings"
        mod = p.d.connectors
        if mod is None or await detail(iid) is None:
            return p.go(LIST)
        try:
            got = await mod.run_settings.apply(iid, change, actor="owner:panel")
        except ConnectorError as exc:
            p.problem(rq.owner.id_hash, page, exc)
            return p.go(page, "mcp_bad")
        if got.state == "error" and got.last_error:
            return p.go(page, "mcp_saved_error")
        return p.go(page, ok)

    @p.post("/panel/mcp/{iid}/args")
    async def mcp_args(rq: Rq) -> Response:
        from selfmcp_server.connectors.runsettings import Change

        if rq.field("action") == "default":
            return await change_run(rq, Change(args=None))
        lines = [ln.strip() for ln in str(rq.form.get("args", "")).splitlines()]
        return await change_run(rq, Change(args=[a for a in lines if a]))

    @p.post("/panel/mcp/{iid}/env")
    async def mcp_env(rq: Rq) -> Response:
        from selfmcp_server.connectors.runsettings import Change

        name = rq.field("name")
        if rq.field("action") == "remove":
            return await change_run(rq, Change(remove_env=[name]))
        value = str(rq.form.get("value", ""))
        if rq.field("secret") == "1":
            return await change_run(rq, Change(secret_env={name: value}),
                                    "mcp_secret_saved")
        return await change_run(rq, Change(env={name: value}, plain_env=[name]))

    @p.post("/panel/mcp/{iid}/file")
    async def mcp_file(rq: Rq) -> Response:
        from selfmcp_server.connectors.runsettings import Change

        path = rq.field("path")
        if rq.field("action") == "remove":
            return await change_run(rq, Change(remove_files=[path]))
        return await change_run(rq, Change(files=[{
            "path": path, "content": str(rq.form.get("content", "")),
            "secret": rq.field("secret") == "1"}]), "mcp_file_saved")

    @p.post("/panel/mcp/{iid}/data/clear")
    async def mcp_data_clear(rq: Rq) -> Response:
        iid = rq.path("iid")
        page = f"{LIST}/{iid}/settings"
        mod = p.d.connectors
        if mod is None or await detail(iid) is None:
            return p.go(LIST)
        if rq.field("understand") != "1":
            return p.go(page, "mcp_clear_confirm")
        try:
            await mod.run_settings.clear_data(iid, actor="owner:panel")
        except Exception as exc:  # the folder stays where it was
            p.problem(rq.owner.id_hash, page, exc)
            return p.go(page, "mcp_bad")
        return p.go(page, "mcp_data_cleared")

    @p.post("/panel/mcp/{iid}/copy")
    async def mcp_copy(rq: Rq) -> Response:
        """Another copy with its own name (one per account): asks for the factor like
        any install."""
        from selfmcp_server.connectors.registry import NoRuntime

        iid = rq.path("iid")
        page = f"{LIST}/{iid}/settings"
        mod = p.d.connectors
        d = await detail(iid)
        ns = rq.field("namespace").lower()
        if mod is None or d is None:
            return p.go(LIST)
        if not re.match(r"^[a-z][a-z0-9_]{0,11}$", ns):
            return p.go(page, "bad_namespace")
        session_hash = rq.owner.id_hash

        async def run(_token: ApprovalToken) -> str:
            try:
                got = await mod.run_settings.copy(iid, ns, actor="owner:panel")
            except NoRuntime:
                return page + "?m=no_runtime"
            except ConnectorError as exc:
                p.problem(session_hash, page, exc)
                return page + "?m=mcp_bad"
            return f"{LIST}/{got.id}?m=mcp_copied"

        return await p.confirm(rq, "connector.install", f"{d['inst'].connector_id}:{ns}",
                               back=page, run=run, summary=p.t("confirm.copy"),
                               details=[(p.t("confirm.d.service"), d["inst"].title),
                                        (p.t("confirm.d.short_name"), ns)])
