"""Skills (ADR 0099): the owner's skills (``<data>/skills/<name>/SKILL.md``, ARCH §9),
read-only, and the redirects of the Settings and Sharing areas."""

from __future__ import annotations

import logging
from typing import Any

from fastapi.responses import Response

from selfmcp_server.panel.core import Panel, Rq

log = logging.getLogger("selfmcp.panel")


def add(p: Panel) -> None:
    @p.get("/panel/skills")
    async def skills(rq: Rq) -> Response:
        rows: list[Any] = []
        store = p.d.skills
        if store is not None:
            try:
                rows = sorted(await store.list(), key=lambda s: s.name.lower())
            except Exception:
                log.warning("skills store unavailable for the panel")
                rows = []
        return p.page(rq, "skills.html", section="skills", title_key="skills.title",
                      rows=rows, available=store is not None)

    @p.get("/panel/settings")
    async def settings_home(rq: Rq) -> Response:
        return p.go("/panel/devices")

    @p.get("/panel/sharing")
    async def sharing_home(rq: Rq) -> Response:
        return p.go("/panel/share")
