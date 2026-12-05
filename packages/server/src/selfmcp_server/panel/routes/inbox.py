"""Inbox: drafts, update proposals, effects review, upstream questions, notices."""

from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi.responses import Response

from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_core.contracts.connectors import ConnectorError
from selfmcp_core.contracts.outbox import Approval
from selfmcp_server.panel.core import Panel, Rq
from selfmcp_server.panel.data import PREVIEW_CHARS, accept_effects, inbox_data
from selfmcp_server.panel.routes.share import draft_details

BACK = "/panel/inbox"


def add(p: Panel) -> None:
    @p.get("/panel/inbox")
    async def inbox(rq: Rq) -> Response:
        """A decisions center (ADR 0101): grouped by what is decided, each item says who
        asked, what happens on Approve, and is decided in place."""
        from selfmcp_server.panel.routes.home import NEEDS_OWNER

        box = await inbox_data(p.d)
        who: dict[str, list[tuple[str, str]]] = {}
        for c in box.drafts:
            who[c.draft.id] = await draft_details(p, c.draft.principal_id)
        attention: list[Any] = []
        if p.d.connectors is not None:
            try:
                attention = [i for i in await p.d.connectors.registry.instances()
                             if i.state in NEEDS_OWNER]
            except Exception:
                attention = []
        errors = [n for n in box.notices if n.topic.startswith("connector.")]
        other = [n for n in box.notices if not n.topic.startswith("connector.")]
        changes = len(box.connect) + len(box.updates) + len(box.effects)
        groups = [("drafts", len(box.drafts)), ("questions", len(box.questions)),
                  ("changes", changes), ("problems", len(attention) + len(errors)),
                  ("notices", len(other))]
        return p.page(rq, "inbox.html", section="inbox", title_key="inbox.title",
                      box=box, who=who, attention=attention, errors=errors, other=other,
                      groups=[g for g in groups if g[1]],
                      total=sum(n for _, n in groups),
                      can_reject=p.d.outbox is not None)

    @p.get("/panel/inbox/badge")
    async def badge(rq: Rq) -> Response:
        box = await inbox_data(p.d, previews=False)
        return p.fragment("_badge.html", n=box.total)

    # ---- drafts
    @p.post("/panel/inbox/draft/{draft_id}/approve")
    async def draft_approve(rq: Rq) -> Response:
        draft_id = rq.path("draft_id")
        draft = await p.d.outbox.get(draft_id) if p.d.outbox is not None else None
        if draft is None or draft.status != "pending":
            return p.go(BACK, "draft_gone")

        async def run(token: ApprovalToken) -> str:
            try:
                await p.d.outbox.approve(draft_id, Approval.from_token(token))
            except Exception:
                return BACK + "?m=draft_failed"
            return BACK + "?m=draft_approved"

        # the factor is asked on a page that shows what is sent (ARCH §7.1 "preview ->
        # Approve"); the text is the model's, so it is boxed as untrusted
        try:
            pv = await p.d.outbox.preview(draft_id)
        except Exception:
            pv = None
        preview = json.dumps(pv, indent=1, ensure_ascii=False,
                             default=str)[:PREVIEW_CHARS] if pv else None
        # a guest's draft starts with the server-rendered "Requested by GUEST ..." (G16)
        guest = await draft_details(p, draft.principal_id)
        # the outbox is the acting module: it consumes the token (ADR 0040 #1)
        return await p.confirm(
            rq, "draft.approve", draft_id, back=BACK, run=run, consume=False,
            summary=p.t("confirm.guest_draft") if guest else p.t("confirm.draft"),
            preview=preview,
            details=[*guest, (p.t("confirm.d.tool"), draft.exposed_name),
                     (p.t("inbox.draft.id"), draft.id)])

    @p.post("/panel/inbox/draft/{draft_id}/reject")
    async def draft_reject(rq: Rq) -> Response:
        draft_id = rq.path("draft_id")
        if p.d.outbox is None:
            return p.go(BACK, "draft_gone")
        try:
            reject = getattr(p.d.outbox, "reject", None)
            if reject is not None:
                await reject(draft_id, via="panel")
            else:
                # No proof was asked for a reject (ADR 0047 #5), and the record says so:
                # ``method`` is how the session signed in, ``factor`` that none was given.
                await p.d.outbox.approve(draft_id, Approval(
                    method="passkey" if rq.owner.strong else "totp", decided_by="owner",
                    decided_at=p.d.clock.now(), approve=False,
                    evidence={"via": "panel", "factor": "none",
                              "session_login": rq.owner.method}))
        except Exception:
            return p.go(BACK, "draft_gone")
        return p.go(BACK, "draft_rejected")

    # ---- update proposals
    def _update_id(rq: Rq) -> uuid.UUID | None:
        try:
            return uuid.UUID(rq.path("update_id"))
        except ValueError:
            return None

    @p.post("/panel/inbox/update/{update_id}/approve")
    async def update_approve(rq: Rq) -> Response:
        uid = _update_id(rq)
        mod = p.d.connectors
        prop = await mod.registry.store.get_update(uid) if mod and uid else None
        if mod is None or prop is None or prop.status != "pending":
            return p.go(BACK, "update_gone")

        async def run(_token: ApprovalToken) -> str:
            try:
                await mod.registry.decide_update(prop.id, approve=True, actor="owner")
            except ConnectorError:
                return BACK + "?m=update_failed"
            return BACK + "?m=update_approved"

        return await p.confirm(
            rq, "connector.update", str(prop.id), back=BACK, run=run,
            summary=p.t("confirm.update"),
            details=[(p.t("confirm.d.connector"), prop.connector_id),
                     (p.t("inbox.update.to"), prop.to_digest)])

    @p.post("/panel/inbox/update/{update_id}/reject")
    async def update_reject(rq: Rq) -> Response:
        uid = _update_id(rq)
        if p.d.connectors is None or uid is None:
            return p.go(BACK, "update_gone")
        try:
            await p.d.connectors.registry.decide_update(uid, approve=False, actor="owner")
        except ConnectorError:
            return p.go(BACK, "update_gone")
        return p.go(BACK, "update_rejected")

    # ---- effects review
    @p.post("/panel/inbox/effects/{connector_id}/accept")
    async def effects_accept(rq: Rq) -> Response:
        cid = rq.path("connector_id")
        mod = p.d.connectors
        conn = await mod.registry.connector(cid) if mod is not None else None
        if mod is None or conn is None:
            return p.go(BACK, "update_gone")

        async def run(_token: ApprovalToken) -> str:
            await accept_effects(mod, cid)
            return BACK + "?m=effects_accepted"

        return await p.confirm(rq, "connector.update", f"effects:{cid}", back=BACK, run=run,
                               summary=p.t("confirm.effects"), require_passkey=True,
                               details=[(p.t("confirm.d.connector"), cid)])

    # ---- upstream questions
    def _owner_session() -> Any:
        from selfmcp_server.gateway.elicit_relay import OwnerSession

        return OwnerSession("panel")

    @p.post("/panel/inbox/question/{item_id}")
    async def question(rq: Rq) -> Response:
        from selfmcp_server.gateway.elicit_relay import RelayError, coerce_field

        relay = p.d.questions
        if relay is None:
            return p.go(BACK, "question_gone")
        item_id = rq.path("item_id")
        try:
            if rq.field("action") == "decline":
                await relay.decline(item_id, session=_owner_session())
                return p.go(BACK, "question_declined")
            item = await relay.get(item_id)
            content: dict[str, Any] | None = None
            if item.mode == "form":
                schema = item.schema or {}
                props = schema.get("properties") or {}
                content = {}
                for name, raw in rq.fields("ans.").items():
                    spec = props.get(name)
                    if spec is None or raw == "":
                        continue
                    content[name] = coerce_field(schema, name, raw)
                for name, spec in props.items():  # an unticked checkbox sends nothing
                    if isinstance(spec, dict) and spec.get("type") == "boolean":
                        content.setdefault(name, False)
            await relay.answer(item_id, content, session=_owner_session())
        except RelayError:
            return p.go(BACK, "question_invalid")
        return p.go(BACK, "question_answered")

    # ---- notices
    @p.post("/panel/inbox/notice/{item_id}/dismiss")
    async def dismiss(rq: Rq) -> Response:
        if p.d.inbox is not None:
            await p.d.inbox.resolve(rq.path("item_id"), "dismissed", via="inbox:panel")
        if rq.htmx:
            return p.html("")  # the row is swapped out
        return p.go(BACK, "notice_dismissed")
