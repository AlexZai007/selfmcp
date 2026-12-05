"""Setup: connected services and the generic setup page (config form and the steps a
connector asks for), drawn by core inside the owner's panel session (ARCH §4.6)."""

from __future__ import annotations

from typing import Any

from fastapi.responses import Response

from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_core.contracts.connectors import ConnectorError
from selfmcp_server.panel.core import Panel, Rq

SETUP_STATES = ("needs_config", "authenticating", "auth_required", "error")


def add(p: Panel) -> None:
    @p.get("/panel/setup")
    async def setup_list(rq: Rq) -> Response:
        mod = p.d.connectors
        rows: list[dict[str, Any]] = []
        if mod is not None:
            sinks = {o["instance"]: o for o in await mod.notify.options()} \
                if mod.notify is not None else {}
            for i in await mod.registry.instances():
                if i.state == "removed":
                    continue
                rows.append({"i": i, "setup": i.state in SETUP_STATES,
                             "sink": sinks.get(i.id)})
        return p.page(rq, "setup_list.html", section="setup", title_key="setup.title",
                      rows=rows, available=mod is not None)

    async def frame(iid: str) -> dict[str, Any] | None:
        from selfmcp_server.connectors import policy

        mod = p.d.connectors
        if mod is None:
            return None
        inst = await mod.registry.instance(iid)
        if inst is None or inst.state == "removed":
            return None
        mj = await mod.registry.manifest_json(iid)
        pub = mj.get("publisher") if isinstance(mj.get("publisher"), dict) else {}
        safe = policy.safe_publisher((pub or {}).get("name"),
                                     server_hosts=mod.setup.server_hosts)
        return {"inst": inst, "publisher": safe, "started": mod.setup.last_request(iid)}

    def current(rq: Rq, iid: str) -> Any:
        mod = p.d.connectors
        sid = p.setup_sessions.get((rq.owner.id_hash, iid))
        sess = mod.setup.session(sid) if mod is not None and sid else None
        return sess if sess is not None and sess.instance_id == iid else None

    async def render(rq: Rq, iid: str, *, error: str | None = None,
                     reported: str | None = None, status: int = 200) -> Response:
        """``error`` is panel wording; ``reported`` is what the connector or its driver
        said and is shown as marked data next to it."""
        from selfmcp_server.connectors import policy

        fr = await frame(iid)
        if fr is None or p.d.connectors is None:
            return p.message(rq, "setup.unknown", 404, back="/panel/setup")
        sess = current(rq, iid)
        ctx: dict[str, Any] = {"view": "start", "form": None, "step": None, "fields": [],
                               "hosts": {}, "retry": None, "error": error, "why": None,
               "install": False,
                               "reported": reported or (sess.message if sess else None)}
        if sess is None and fr["inst"].state not in SETUP_STATES:
            # nothing to start: a "Start setup" button here only ever answered 409
            # (ADR 0095); say whether it runs, or why it cannot
            from selfmcp_server.connectors.front import ConnectorFront

            mod = p.d.connectors
            conn = await mod.registry.connector(fr["inst"].connector_id)
            ctx.update(view="idle", why=ConnectorFront(mod).not_running(fr["inst"], conn),
                       install=conn is not None and mod.registry.never_installed(conn))
        elif sess is not None:
            ctx["view"] = sess.phase
            if sess.phase == "config":
                try:
                    ctx["form"] = await p.d.connectors.setup.config_form(iid)
                except policy.SetupTextRejected:
                    ctx.update(view="refused", error=None)
            elif sess.phase == "step" and sess.step is not None:
                props = sess.step.schema.get("properties") or {}
                ctx.update(step=sess.step, retry=sess.retry_after_s,
                           fields=[(n, s) for n, s in props.items() if isinstance(s, dict)])
                for name, spec in ctx["fields"]:
                    url = spec.get("x-help-url")
                    if isinstance(url, str) and url in sess.help_hosts:
                        ctx["hosts"][name] = sess.help_hosts[url]
        return p.page(rq, "setup.html", status=status, section="setup",
                      title_key="setup.page_title", iid=iid, **fr, **ctx)

    @p.get("/panel/setup/{iid}")
    async def setup_page(rq: Rq) -> Response:
        return await render(rq, rq.path("iid"))

    @p.post("/panel/setup/{iid}")
    async def setup_post(rq: Rq) -> Response:
        iid = rq.path("iid")
        mod = p.d.connectors
        if mod is None or await frame(iid) is None:
            return p.message(rq, "setup.unknown", 404, back="/panel/setup")
        action = rq.field("action")
        sess = current(rq, iid)
        inst = await mod.registry.instance(iid)
        if action in ("start", "restart") and inst is not None \
                and inst.state not in SETUP_STATES:
            return await render(rq, iid)  # nothing to set up: the page says why
        try:
            if action == "install":
                # the owner approved this connector at review; its package was never
                # installed because running packages was off then (ADR 0095)
                await mod.registry.retry_install(iid)
                return p.go(f"/panel/setup/{iid}")
            if action in ("start", "restart"):
                new = await mod.setup.start(iid, principal=None, client="the panel",
                                            device="panel session")
                p.setup_sessions[(rq.owner.id_hash, iid)] = new.id
            elif sess is None:
                return await render(rq, iid, error=p.t("setup.expired"), status=409)
            elif action == "config":
                # answers go to the driver once; never stored, logged or echoed back
                await mod.setup.submit_config(sess.id, rq.fields("cfg."),
                                              rq.fields("secret."))
            elif action == "step":
                await mod.setup.submit(sess.id, rq.fields("ans."))
            else:
                return p.message(rq, "error.bad_request", 400, back=f"/panel/setup/{iid}")
        except ConnectorError as exc:
            return await render(rq, iid, error=p.t("setup.refused"),
                                reported=str(exc)[:300], status=409)
        return p.go(f"/panel/setup/{iid}")

    # ---- notification sink switches (ARCH §7.3; enabling needs the human factor)
    @p.post("/panel/setup/{iid}/notify")
    async def notify(rq: Rq) -> Response:
        from selfmcp_server.connectors.notify.service import NotifyRefused

        iid = rq.path("iid")
        mod = p.d.connectors
        svc = mod.notify if mod is not None else None
        if svc is None:
            return p.go("/panel/setup")
        action = rq.field("action")
        try:
            if action == "disable":
                await svc.disable(iid)
                return p.go("/panel/setup", "notify_off")
            if action == "previews_off":
                await svc.set_previews(iid, False)
                return p.go("/panel/setup", "notify_saved")
            if action == "test":
                got = await svc.test(iid)
                return p.go("/panel/setup", "notify_test_ok" if got.ok else "notify_test_failed")
            if action not in ("enable", "previews_on") or rq.field("accept") != "1":
                return p.go("/panel/setup", "notify_confirm")
            opts = {o["instance"]: o for o in await svc.options()}
            if iid not in opts:
                return p.go("/panel/setup", "notify_refused")
        except NotifyRefused:
            return p.go("/panel/setup", "notify_refused")
        previews = action == "previews_on" or rq.field("previews") == "1"

        async def run(_token: ApprovalToken) -> str:
            try:
                await svc.enable(iid, accept_warning=True, previews=previews)
            except NotifyRefused:
                return "/panel/setup?m=notify_refused"
            return "/panel/setup?m=notify_on"

        return await p.confirm(
            rq, "notify.enable", iid, back="/panel/setup", run=run,
            summary=p.t("confirm.notify"),
            details=[(p.t("confirm.d.service"), str(opts[iid]["title"])),
                     (p.t("setup.sink.previews"),
                      p.t("common.yes") if previews else p.t("common.no"))])
