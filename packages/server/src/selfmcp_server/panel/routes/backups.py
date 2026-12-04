"""Backups (ARCH §14.2; ADR 0078, ADR 0082): where backups go, the last successful one,
the weekly check and the recent runs, with a warning when none succeeded lately.
Read-only: the host timer runs them and `selfmcp-install restore` restores."""

from __future__ import annotations

from typing import Any

from fastapi.responses import Response

from selfmcp_server.panel.core import Panel, Rq


def add(p: Panel) -> None:
    @p.get("/panel/backups")
    async def backups(rq: Rq) -> Response:
        from selfmcp_server.ops.backup.panel import view

        src: Any = getattr(p.d, "backups", None)
        if src is None:
            return p.page(rq, "backups.html", section="backups", title_key="backups.title",
                          s=None, history=[])
        runs = await src.history()
        return p.page(rq, "backups.html", section="backups", title_key="backups.title",
                      s=view(src.target(), runs), history=runs)
