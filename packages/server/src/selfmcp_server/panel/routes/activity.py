"""Activity: what the AI clients did, newest first, in plain language (ARCH §12.1)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi.responses import Response

from selfmcp_server.panel.core import Panel, Rq

PAGE = 50


def add(p: Panel) -> None:
    @p.get("/panel/activity")
    async def activity(rq: Rq) -> Response:
        before: datetime | None = None
        if rq.query("before"):
            try:
                before = datetime.fromisoformat(rq.query("before"))
            except ValueError:
                before = None
        rows: list[Any] = []
        devices: dict[Any, str] = {}
        if p.d.activity is not None:
            rows = list(await p.d.activity.recent(limit=PAGE, before=before))
        if p.d.devices is not None and rows:
            devices = {d.id: d.name
                       for d in await p.d.devices.list("owner", include_revoked=True)}
        more = rows[-1].ts.isoformat() if len(rows) == PAGE else None
        ctx: dict[str, Any] = {"rows": rows, "devices": devices, "more": more}
        if rq.htmx:
            return p.fragment("_activity_rows.html", **ctx)
        return p.page(rq, "activity.html", section="activity", title_key="activity.title",
                      available=p.d.activity is not None, **ctx)
