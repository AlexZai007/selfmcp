"""What the panel's Backups screen reads (ARCH §14.2; ADR 0078, wired in ADR 0082): the
target kind and the last successful backup from the setup state, and the runs from
``backup_run``. Read-only: backups run from the host timer, restores from the installer.
No credential or snapshot content ever reaches the page."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from selfmcp_core.contracts.backups import BACKUP_KINDS

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

# The nightly job runs every 24 h; past this the screen warns that backups are not running.
STALE_AFTER = timedelta(hours=48)


@dataclass
class BackupsSource:
    target_fn: Callable[[], Mapping[str, Any]]  # the setup state's ``backup`` record
    history_fn: Callable[[], Awaitable[Sequence[Mapping[str, Any]]]] | None = None

    def target(self) -> dict[str, Any]:
        """Kind and ``verified_at`` only (the record also holds sealed credentials)."""
        try:
            b = dict(self.target_fn() or {})
        except Exception:
            b = {}
        kind = b.get("kind") if b.get("kind") in BACKUP_KINDS else None
        verified = b.get("verified_at")
        try:
            when = datetime.fromisoformat(verified) if isinstance(verified, str) else None
        except ValueError:
            when = None
        return {"kind": kind, "verified_at": when}

    async def history(self) -> list[dict[str, Any]]:
        if self.history_fn is None:
            return []
        try:
            return [dict(r) for r in await self.history_fn()]
        except Exception:
            return []


def view(target: Mapping[str, Any], runs: Sequence[Mapping[str, Any]],
         now: datetime | None = None) -> dict[str, Any]:
    from selfmcp_server.ops.backup.service import summarize

    now = now or datetime.now(UTC)
    s = summarize(runs)
    last_ok = s["last_ok_backup"]
    ok_at = (last_ok or {}).get("finished_at") or target.get("verified_at")
    kind = target.get("kind")
    if kind is None:
        problem = "no_target"
    elif kind == "none":
        problem = "off"
    elif ok_at is None:
        problem = "never"
    elif now - ok_at > STALE_AFTER:
        problem = "stale"
    elif s["last_backup"] is not None and s["last_backup"]["state"] != "ok":
        problem = "last_failed"
    else:
        problem = None
    return {"kind": kind, "last_ok_at": ok_at, "last_backup": s["last_backup"],
            "last_check": s["last_check"], "problem": problem}


def source_for(ctx: AppContext) -> BackupsSource:
    from selfmcp_server.ops.backup.service import _setup_state

    def target() -> Mapping[str, Any]:
        return _setup_state(ctx).get("backup") or {}

    history_fn = None
    if not ctx.settings.use_fakes:
        from sqlalchemy import text

        async def history_fn() -> Sequence[Mapping[str, Any]]:
            async with ctx.sessions() as s:
                rows = (await s.execute(text(
                    "SELECT id, kind, state, snapshot_id, bytes_added, error_scrubbed, "
                    "started_at, finished_at FROM backup_run "
                    "ORDER BY started_at DESC LIMIT 20"))).mappings().all()
            return [dict(r) for r in rows]
    return BackupsSource(target_fn=target, history_fn=history_fn)
