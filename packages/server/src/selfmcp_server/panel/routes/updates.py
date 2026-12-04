"""Updates (ARCH §14.1; ADR 0076): installed version, the waiting release with its
changelog and why it waits, the hold button, "check now", "update now", the last refusal
(downgrade, expired metadata, bad signature...) and the finished runs.

"Update now" skips the 03:00-05:00 window and a hold, never the 72 h stable lag; it
applies the same signed release that would apply on its own, so it needs the panel
session and CSRF, not an approval factor. The changelog is project text from a signed
release, still shown as data (``v()``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi.responses import Response

from selfmcp_server.panel.core import Panel, Rq

BACK = "/panel/updates"


def _ts(v: Any) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        return None


def view(state: dict[str, Any]) -> dict[str, Any]:
    """The bits of the updater state the template shows (no raw JSON in the page)."""
    pending = state.get("pending") or None
    run = state.get("run") or None
    reject = state.get("last_reject") or None
    installed = state.get("installed") or {}
    self_ref = (installed.get("images") or {}).get("updater")
    return {
        "version": installed.get("version"), "seq": installed.get("seq"),
        "channel": state.get("channel"), "held": bool(state.get("held")),
        "busy": bool(state.get("busy")),
        "last_check": _ts(state.get("last_check_at")),
        "pending": None if not pending else {
            "version": pending.get("version"), "reason": pending.get("reason"),
            "apply_at": _ts(pending.get("apply_at"))},
        "changelog": state.get("pending_changelog") or "",
        "reject": None if not reject else {"reason": reject[0], "message": reject[1]},
        "run": None if not run else {"to": run.get("to_version"), "phase": run.get("phase"),
                                     "error": run.get("error")},
        "self_ref": self_ref,
        # stale metadata (feed blocked, dead mirror or a freeze attack; ADR 0081 #5)
        "frozen": bool(state.get("frozen")),
        "expired_at": _ts(state.get("installed_expires_at")),
        "last_verified": _ts(state.get("last_verified_at")),
        "bad_seqs": [int(x) for x in state.get("bad_seqs") or [] if isinstance(x, int)],
    }


def add(p: Panel) -> None:
    def source() -> Any:
        return getattr(p.d, "updates", None)

    @p.get("/panel/updates")
    async def updates(rq: Rq) -> Response:
        src = source()
        state: dict[str, Any] | None = None
        problem: str | None = None
        if src is None or not src.configured:
            problem = "not_configured"
        else:
            try:
                raw = await src.state()
            except Exception:
                raw, problem = None, "unreachable"
            if raw is None and problem is None:
                problem = "not_initialised"
            state = view(raw) if raw else None
        history = list(await src.history()) if src is not None else []
        return p.page(rq, "updates.html", section="updates", title_key="updates.title",
                      s=state, problem=problem, history=history)

    async def act(rq: Rq, fn: str, ok_flash: str) -> Response:
        src = source()
        if src is None or not src.configured:
            return p.go(BACK, "updater_unavailable")
        try:
            done = await getattr(src, fn)()
        except Exception:
            return p.go(BACK, "updater_unavailable")
        return p.go(BACK, ok_flash if done else "updater_busy")

    @p.post("/panel/updates/check")
    async def check(rq: Rq) -> Response:
        return await act(rq, "check", "update_check_started")

    @p.post("/panel/updates/apply-now")
    async def apply_now(rq: Rq) -> Response:
        return await act(rq, "apply_now", "update_now_started")

    @p.post("/panel/updates/hold")
    async def hold(rq: Rq) -> Response:
        src = source()
        value = rq.field("held")
        if value not in ("on", "off"):
            return p.go(BACK, "settings_bad")
        if src is None or not src.configured:
            return p.go(BACK, "updater_unavailable")
        try:
            done = await src.hold(value == "on")
        except Exception:
            return p.go(BACK, "updater_unavailable")
        if not done:
            return p.go(BACK, "updater_busy")
        return p.go(BACK, "update_held" if value == "on" else "update_released")
