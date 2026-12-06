"""Advanced -> Usage statistics (ADR 0105; docs/TELEMETRY.md): whether anything is sent
and why, the last daily payload and the last heartbeat exactly as sent, what the next ones
would be, the owner's on/off choice and a fresh install id."""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi.responses import Response

from selfmcp_server.panel.core import Panel, Rq

BACK = "/panel/advanced/statistics"
log = logging.getLogger(__name__)


def pretty(body: bytes | None) -> str | None:
    """The sent bytes, indented for reading (same keys and values, nothing added)."""
    if body is None:
        return None
    try:
        return json.dumps(json.loads(body), indent=2, sort_keys=True)
    except ValueError:
        return body.decode("utf-8", "replace")


def why_off(st: dict[str, Any]) -> str | None:
    if st["enabled"]:
        return None
    if st["choice"] is None:
        return "no_choice"
    if st["choice"] is False:
        return "owner_off"
    if not st["env_enabled"]:
        return "env_off"
    return "no_endpoint"


def add(p: Panel) -> None:
    @p.get(BACK)
    async def statistics(rq: Rq) -> Response:
        t = p.d.telemetry
        if t is None:
            return p.page(rq, "statistics.html", section="advanced",
                          title_key="statistics.title", st=None)
        st = t.status()
        daily, beat = await t.last_daily(), await t.last_beat()
        try:
            next_daily, next_beat = await t.previews()
        except Exception:  # the preview reads the call log; the page works without it
            log.warning("statistics preview failed", exc_info=True)
            next_daily = next_beat = None
        return p.page(rq, "statistics.html", section="advanced",
                      title_key="statistics.title", st=st, off=why_off(st),
                      daily=daily, daily_json=pretty(daily.payload if daily else None),
                      beat=beat, beat_json=pretty(beat.body if beat else None),
                      next_daily=pretty(next_daily), next_beat=pretty(next_beat))

    @p.post(BACK + "/choice")
    async def choice(rq: Rq) -> Response:
        t, value = p.d.telemetry, rq.field("statistics")
        if t is None or value not in ("on", "off"):
            return p.go(BACK, "settings_bad")
        await t.set_choice(value == "on")
        return p.go(BACK, "statistics_on" if value == "on" else "statistics_off")

    @p.post(BACK + "/rotate")
    async def rotate(rq: Rq) -> Response:
        if p.d.telemetry is None:
            return p.go(BACK, "settings_bad")
        await p.d.telemetry.rotate()
        return p.go(BACK, "statistics_rotated")
