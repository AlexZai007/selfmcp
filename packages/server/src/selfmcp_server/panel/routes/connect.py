"""Add MCP -> Review: paste box, searchable catalog, the review screen (ADR 0096: under
the MCP screen; the old ``/panel/connect`` redirects to ``/panel/mcp/add``)."""

from __future__ import annotations

import re
from typing import Any

from fastapi.responses import Response

from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_core.contracts.connectors import ConnectorError
from selfmcp_server.connectors.registry import NoRuntime
from selfmcp_server.panel.core import Panel, Rq

BACK = "/panel/mcp/add"
MAX_FAILURES = 50
NEEDS_SETUP = ("needs_config", "auth_required", "authenticating")
_NS = re.compile(r"^[a-z][a-z0-9_]{0,11}$")
_DRAFT = re.compile(r"^d_[A-Za-z0-9_-]{1,40}$")
_keep: set[Any] = set()  # running marketplace imports (a task needs a reference)


def diff_rows(diff: dict[str, Any]) -> list[tuple[str, str, str]]:
    """(what, part, text) for the review page: source/network from -> to, secret slots
    and config fields added / removed. Texts are data (``v()``) on the page."""
    def text(x: Any) -> str:
        if isinstance(x, dict):
            return ", ".join(f"{k}: {text(v)}" for k, v in x.items()) or "-"
        if isinstance(x, list | tuple):
            return ", ".join(text(v) for v in x) or "-"
        return str(x)[:200]

    rows: list[tuple[str, str, str]] = []
    for what in ("source", "secrets", "network", "config"):
        part = diff.get(what)
        if isinstance(part, dict):
            for key in ("from", "to", "added", "removed"):
                if key in part:
                    rows.append((what, key, text(part[key])[:400]))
    return rows


def add(p: Panel) -> None:
    def review_backend() -> Any:
        mod = p.d.connectors
        return mod.review if mod is not None else None

    # why the last install of a draft failed, in the connector's words (shown as data)
    failures: dict[str, str] = {}

    def failed(key: str, exc: Exception) -> None:
        if len(failures) >= MAX_FAILURES:
            failures.pop(next(iter(failures)))
        failures[key] = str(exc)[:400] or type(exc).__name__

    async def overview(rq: Rq, *, results: list[Any] | None = None,
                       error: str | None = None, status: int = 200) -> Response:
        mod = p.d.connectors
        drafts: list[Any] = []
        if mod is not None and mod.review is not None:
            drafts = [d for d in await mod.review.drafts.all() if d.status == "pending"]
        catalog = list(await p.d.catalog.entries()) if p.d.catalog is not None else []
        q = rq.query("q").strip().lower()[:80]
        if q:
            catalog = [c for c in catalog
                       if q in f"{c.id} {c.title} {c.description}".lower()]
        market = await market_view(rq, q)
        return p.page(rq, "mcp_add.html", status=status, section="mcp",
                      title_key="connect.title", drafts=drafts, q=q, market=market,
                      catalog=catalog, results=results, error=error,
                      available=mod is not None and mod.review is not None,
                      no_runtime=mod is not None and mod.registry.runtime_required
                      and not mod.registry.runtime_available,
                      max_chars=p.d.settings.max_paste_chars)

    async def market_view(rq: Rq, q: str) -> dict[str, Any] | None:
        """The marketplace part of the page (ADR 0101), from the last stored snapshot."""
        from datetime import datetime

        from selfmcp_server.panel.market import CATEGORIES, view

        m = p.d.market
        if m is None:
            return None
        try:
            snap = await m.snapshot()
        except Exception:
            return None
        cat = rq.query("cat") if rq.query("cat") in CATEGORIES else ""
        sort = rq.query("sort") if rq.query("sort") in ("popular", "recent", "stars") \
            else "popular"
        try:
            pages = max(1, min(int(rq.query("n") or 1), 20))
        except ValueError:
            pages = 1
        from selfmcp_server.panel.market import PAGE_SIZE

        out = view(snap, q=q, cat=cat, sort=sort, limit=PAGE_SIZE * pages)
        try:
            fetched = datetime.fromisoformat(snap.fetched_at) if snap.fetched_at else None
        except ValueError:
            fetched = None
        failed = sorted(k for k, v in snap.sources.items() if v != "ok")
        return {**out, "next": pages + 1, "cat": cat, "sort": sort, "cats": CATEGORIES,
                "fetched": fetched, "failed": failed, "running": m.running,
                "can_refresh": m.get is not None}

    @p.post("/panel/mcp/add/refresh")
    async def market_refresh(rq: Rq) -> Response:
        import asyncio

        m = p.d.market
        if m is None or m.get is None:
            return p.go(BACK, "market_off")
        if not m.running:
            task = asyncio.get_running_loop().create_task(m.refresh())
            _keep.add(task)
            task.add_done_callback(_keep.discard)
        return p.go(BACK, "market_refreshing")

    @p.get("/panel/connect")
    async def connect(rq: Rq) -> Response:
        return p.go(BACK)

    @p.get("/panel/mcp/add")
    async def add_page(rq: Rq) -> Response:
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
        existing = await existing_diff(d)
        return p.page(rq, "review.html", section="mcp", title_key="review.title", d=d,
                      files=review_files(d),
                      failure=failures.get(d.id), existing=existing,
                      diff=diff_rows(existing) if existing is not None else [],
                      s=s, confidence=conf, publisher=publisher(d),
                      can_check=bool(hints) and not d.probes
                      and getattr(review_backend(), "prober", None) is not None,
                      effects={k: list(v) for k, v in effects.items() if v},
                      installable=d.outcome == "draft" and d.manifest is not None,
                      error=None)

    def review_files(d: Any) -> list[dict[str, Any]]:
        """What the entry reads (ADR 0100): path, where it was on the computer and what
        arrived already (plain content shown, a secret one only as "in the vault")."""
        plain = {str(f.get("path")): str(f.get("content") or "") for f in d.files}
        out = []
        for n in d.inference.get("files") or []:
            path = str(n.get("path"))
            have = "vault" if path in d.file_refs else ("plain" if path in plain else "")
            out.append({"path": path, "local": n.get("local"), "have": have,
                        "content": plain.get(path)})
        for path, content in plain.items():
            if not any(o["path"] == path for o in out):
                out.append({"path": path, "local": None, "have": "plain",
                            "content": content})
        return out

    async def existing_diff(d: Any) -> dict[str, Any] | None:
        """What this paste changes in an installed MCP of the same id (None: new)."""
        fn = getattr(review_backend(), "existing_diff", None)
        if fn is None:
            return None
        try:
            got = await fn(d)
        except ConnectorError:
            return None
        return dict(got) if got is not None else None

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
        replace = await existing_diff(d) is not None
        extra: dict[str, Any] = {"replace": True} if replace else {}
        given = [{"path": path, "content": text, "secret": rq.field(f"file_secret:{path}")
                  == "1"} for path, text in rq.fields("file_content:").items()
                 if text.strip()]
        if given:  # held in memory until the factor is given, never stored as is
            extra["files"] = given

        async def run(_token: ApprovalToken) -> str:
            try:
                inst = await review.approve(d.id, namespace=ns, choices=choices, **extra)
            except NoRuntime:
                return f"/panel/connect/review/{d.id}?m=no_runtime"
            except ConnectorError as exc:
                if type(exc).__name__ == "ManifestChanged":  # installed meanwhile: review it
                    return f"/panel/connect/review/{d.id}?m=update_available"
                failed(d.id, exc)  # the review page says why, in the connector's words
                return f"/panel/connect/review/{d.id}?m=install_failed"
            failures.pop(d.id, None)
            if inst.state in NEEDS_SETUP:
                return f"/panel/setup/{inst.id}?m=installed_setup"
            return f"/panel/mcp/{inst.id}?m=installed"

        title = str((d.manifest or {}).get("title") or (d.manifest or {}).get("id") or d.id)
        s = review.summary(d)

        def yes_no(on: bool) -> str:
            return p.t("common.yes") if on else p.t("common.no")

        # everything this one approval decides is on the page the factor is asked on
        return await p.confirm(
            rq, "connector.install", d.id, back=f"/panel/connect/review/{d.id}", run=run,
            summary=p.t("confirm.update_mcp" if replace else "confirm.install"),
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
        back = rq.field("back") if rq.field("back").startswith("/panel/mcp/") else "/panel/mcp"
        conn = await mod.registry.connector(cid) if mod is not None else None
        if mod is None or conn is None or not _NS.match(ns):
            return p.go(back, "bad_namespace")
        session_hash = rq.owner.id_hash

        async def run(_token: ApprovalToken) -> str:
            try:
                inst = await mod.registry.add_instance(cid, namespace=ns)
            except NoRuntime:
                return back + "?m=no_runtime"
            except ConnectorError as exc:
                p.problem(session_hash, back, exc)
                return back + "?m=install_failed"
            if inst.state in NEEDS_SETUP:
                return f"/panel/setup/{inst.id}?m=installed_setup"
            return f"/panel/mcp/{inst.id}?m=installed"

        return await p.confirm(rq, "connector.install", f"{cid}:{ns}", back=back, run=run,
                               summary=p.t("confirm.instance"),
                               details=[(p.t("confirm.d.connector"), cid),
                                        (p.t("confirm.d.account"), ns)])
