"""Connect -> Review: paste box, catalog, installed connectors, the review screen."""

from __future__ import annotations

import re
from typing import Any

from fastapi.responses import Response

from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_core.contracts.connectors import ConnectorError
from selfmcp_server.connectors.registry import NoRuntime
from selfmcp_server.panel.core import Panel, Rq

BACK = "/panel/connect"
NEEDS_SETUP = ("needs_config", "auth_required", "authenticating")
_NS = re.compile(r"^[a-z][a-z0-9_]{0,11}$")
_DRAFT = re.compile(r"^d_[A-Za-z0-9_-]{1,40}$")


def add(p: Panel) -> None:
    def review_backend() -> Any:
        mod = p.d.connectors
        return mod.review if mod is not None else None

    async def overview(rq: Rq, *, results: list[Any] | None = None,
                       error: str | None = None, status: int = 200) -> Response:
        mod = p.d.connectors
        installed: list[dict[str, Any]] = []
        drafts: list[Any] = []
        if mod is not None:
            insts = [i for i in await mod.registry.instances() if i.state != "removed"]
            for c in await mod.registry.store.connectors():
                mine = [i for i in insts if i.connector_id == c.id]
                if mine:
                    installed.append({
                        "id": c.id, "title": str(c.manifest_json.get("title") or c.id),
                        "trust": c.trust, "instances": mine,
                        "multiple": c.manifest_json.get("instances") == "multiple"})
            if mod.review is not None:
                drafts = [d for d in await mod.review.drafts.all() if d.status == "pending"]
        catalog = list(await p.d.catalog.entries()) if p.d.catalog is not None else []
        return p.page(rq, "connect.html", status=status, section="connect",
                      title_key="connect.title", installed=installed, drafts=drafts,
                      catalog=catalog, results=results, error=error,
                      available=mod is not None and mod.review is not None,
                      no_runtime=mod is not None and mod.registry.runtime_required
                      and not mod.registry.runtime_available,
                      max_chars=p.d.settings.max_paste_chars)

    @p.get("/panel/connect")
    async def connect(rq: Rq) -> Response:
        return await overview(rq)

    @p.post("/panel/connect/paste")
    async def paste(rq: Rq) -> Response:
        review = review_backend()
        if review is None:
            return await overview(rq, status=503)
        text = rq.form.get("text", "").strip()
        if not text or len(text) > p.d.settings.max_paste_chars:
            return await overview(rq, error=p.t("connect.paste.bad"), status=400)
        # "Put it on the server anyway" (ADR 0085): the owner has the last word over the
        # keep-on-this-computer default; what cannot run on a server still stays local.
        to_server = rq.form.get("to_server") == "1"
        try:
            # Owner channel: values found in the text may pre-fill secret slots (#13).
            made = await review.paste(text, channel="owner", origin_label="panel paste",
                                      to_server=to_server)
        except ConnectorError:
            return await overview(rq, error=p.t("connect.paste.failed"), status=400)
        ready = [d for d in made if d.outcome == "draft"]
        if len(made) == 1 and ready:
            return p.go(f"/panel/connect/review/{ready[0].id}")
        return await overview(rq, results=made)

    async def load(rq: Rq, *, probe: bool = False) -> Any:
        """The pending draft. ``probe`` (POST only) lets the review backend look at the
        source over the network and save what it saw; a GET only reads (ARCH §7.1)."""
        review = review_backend()
        draft_id = rq.path("draft_id")
        if review is None or not _DRAFT.match(draft_id):
            return None
        try:
            if probe:
                return await review.review(draft_id, owner=True)
            d = await review.drafts.get(draft_id)
        except ConnectorError:
            return None
        return d if d is not None and d.status == "pending" else None

    def publisher(d: Any) -> tuple[str | None, str]:
        """(name as data, or None) and the state: stated / unknown / refused."""
        from selfmcp_server.connectors import policy

        pub = (d.manifest or {}).get("publisher")
        name = pub.get("name") if isinstance(pub, dict) else None
        if not name:
            return None, "unknown"
        mod = p.d.connectors
        safe = policy.safe_publisher(str(name), server_hosts=getattr(
            mod.registry, "server_hosts", ()) if mod is not None else ())
        return (safe, "stated") if safe else (None, "refused")

    @p.get("/panel/connect/review/{draft_id}")
    async def review_page(rq: Rq) -> Response:
        d = await load(rq)
        if d is None:
            return p.message(rq, "review.gone", 404, back=BACK)
        s = review_backend().summary(d)
        effects = s["effects"] if isinstance(s["effects"], dict) else {}
        conf = s.get("confidence")
        if isinstance(conf, dict):
            conf = ", ".join(f"{k}: {v}" for k, v in sorted(conf.items()))
        hints = d.inference.get("review_probes") or []
        if d.outcome == "draft" and not review_backend().runnable(d.inference):
            import dataclasses

            d = dataclasses.replace(d, outcome="no_runtime")  # shown, never stored
        return p.page(rq, "review.html", section="connect", title_key="review.title", d=d,
                      s=s, confidence=conf, publisher=publisher(d),
                      can_check=bool(hints) and not d.probes
                      and getattr(review_backend(), "prober", None) is not None,
                      effects={k: list(v) for k, v in effects.items() if v},
                      installable=d.outcome == "draft" and d.manifest is not None,
                      error=None)

    @p.post("/panel/connect/review/{draft_id}/check")
    async def check(rq: Rq) -> Response:
        d = await load(rq, probe=True)  # the only place probes run: an explicit POST
        if d is None:
            return p.message(rq, "review.gone", 404, back=BACK)
        return p.go(f"/panel/connect/review/{d.id}", "checks_done")

    @p.post("/panel/connect/review/{draft_id}/install")
    async def install(rq: Rq) -> Response:
        from selfmcp_server.connectors.registry import ReviewChoices

        d = await load(rq)
        if d is None or d.outcome != "draft":
            return p.message(rq, "review.gone", 404, back=BACK)
        review = review_backend()
        ns = rq.field("namespace") or None
        if ns is not None and not _NS.match(ns):
            return p.go(f"/panel/connect/review/{d.id}", "bad_namespace")
        choices = ReviewChoices(accept_effects=rq.field("accept_effects") == "1",
                                enable_hints=rq.field("enable_hints") == "1")

        async def run(_token: ApprovalToken) -> str:
            try:
                inst = await review.approve(d.id, namespace=ns, choices=choices)
            except NoRuntime:
                return f"/panel/connect/review/{d.id}?m=no_runtime"
            except ConnectorError:
                return f"/panel/connect/review/{d.id}?m=install_failed"
            if inst.state in NEEDS_SETUP:
                return f"/panel/setup/{inst.id}?m=installed_setup"
            return "/panel/setup?m=installed"

        title = str((d.manifest or {}).get("title") or (d.manifest or {}).get("id") or d.id)
        s = review.summary(d)

        def yes_no(on: bool) -> str:
            return p.t("common.yes") if on else p.t("common.no")

        # everything this one approval decides is on the page the factor is asked on
        return await p.confirm(
            rq, "connector.install", d.id, back=f"/panel/connect/review/{d.id}", run=run,
            summary=p.t("confirm.install"),
            details=[(p.t("confirm.d.service"), title),
                     (p.t("review.source"), str(s["source"] or "-")),
                     (p.t("review.egress"), p.label("egress", s["egress"])),
                     (p.t("confirm.d.short_name"), ns or "-"),
                     (p.t("confirm.d.tool_labels"), yes_no(choices.accept_effects)),
                     (p.t("confirm.d.tool_hints"), yes_no(choices.enable_hints))])

    @p.post("/panel/connect/review/{draft_id}/reject")
    async def reject(rq: Rq) -> Response:
        review = review_backend()
        draft_id = rq.path("draft_id")
        if review is None or not _DRAFT.match(draft_id):
            return p.go(BACK)
        try:
            await review.reject(draft_id)
        except ConnectorError:
            return p.go(BACK)
        return p.go(BACK, "draft_discarded")

    @p.post("/panel/connect/instance")
    async def add_instance(rq: Rq) -> Response:
        mod = p.d.connectors
        cid, ns = rq.field("connector"), rq.field("namespace")
        conn = await mod.registry.connector(cid) if mod is not None else None
        if mod is None or conn is None or not _NS.match(ns):
            return p.go(BACK, "bad_namespace")

        async def run(_token: ApprovalToken) -> str:
            try:
                inst = await mod.registry.add_instance(cid, namespace=ns)
            except NoRuntime:
                return BACK + "?m=no_runtime"
            except ConnectorError:
                return BACK + "?m=install_failed"
            if inst.state in NEEDS_SETUP:
                return f"/panel/setup/{inst.id}?m=installed_setup"
            return "/panel/setup?m=installed"

        return await p.confirm(rq, "connector.install", f"{cid}:{ns}", back=BACK, run=run,
                               summary=p.t("confirm.instance"),
                               details=[(p.t("confirm.d.connector"), cid),
                                        (p.t("confirm.d.account"), ns)])
