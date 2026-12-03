"""Held catalog tools (M4 integration, ADR 0058): release a ``quarantined`` or ``changed``
tool from its ``catalog.hold`` Inbox notice, and the bulk effects review form.

A release always goes through the confirm page, which shows the core-written reason and
the held description (upstream text, boxed as untrusted) next to the one accepted before.
Every release needs an approval bound to the tool and its held definition; a
``quarantined`` tool needs a passkey (ARCH §4.4 "until approved"). The catalog store
checks the token (for ``changed`` holds too), the confirm page consumes it, and the store
closes the hold's ``catalog.hold`` notice on success.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi.responses import Response

from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_server.catalog.core import ReleaseNeedsApproval, release_target
from selfmcp_server.panel.core import Panel, Rq

BACK = "/panel/inbox"
PREVIEW_CHARS = 2_000


def add(p: Panel) -> None:
    from selfmcp_server.catalog.effects import add_panel_routes

    add_panel_routes(p, lambda: p.d.effects_review)

    @p.post("/panel/catalog/release")
    async def release(rq: Rq) -> Response:
        store: Any = p.d.catalog_store
        name = (rq.field("tool") or "")[:200]
        detail = await store.hold_detail(name) if store is not None and name else None
        if detail is None:
            return p.go(BACK, "update_gone")

        async def run(token: ApprovalToken) -> str:
            try:
                ok = await store.release_tool(name, actor="owner", approval=token)
            except ReleaseNeedsApproval:
                return BACK + "?m=update_gone"
            return BACK + ("?m=tool_released" if ok else "?m=update_gone")

        shown = {"now": detail.description}
        if detail.previous_description is not None:
            shown["before"] = detail.previous_description
        return await p.confirm(
            rq, "connector.update",  # = catalog.core.RELEASE_ACTION
            release_target(name, detail.def_hash), back=BACK, run=run,
            require_passkey=detail.status == "quarantined",
            summary=p.t("confirm.catalog_release"),
            preview=json.dumps(shown, indent=1, ensure_ascii=False)[:PREVIEW_CHARS],
            details=[(p.t("confirm.d.tool"), name),
                     (p.t("confirm.d.hold"), p.t(f"inbox.hold.{detail.status}")),
                     (p.t("confirm.d.reason"), detail.reason[:80] or "-")])
