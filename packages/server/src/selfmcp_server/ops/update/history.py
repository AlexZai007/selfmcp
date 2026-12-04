"""``update_run``: the panel's copy of finished updates (ADR 0074 #3). The updater's state
file stays the source of truth; a row is written once per run, again harmlessly."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core.contracts.updater import TERMINAL
from selfmcp_core.db.models.ops import UpdateRunRow
from selfmcp_core.db.models.panel import InboxItemRow
from selfmcp_core.ids import inbox_notice_id
from selfmcp_core.scrub import scrub

OUTCOMES = frozenset(TERMINAL)
KEEP = 50


def row_from_json(d: Mapping[str, Any]) -> dict[str, Any]:
    outcome = str(d["outcome"])
    if outcome not in OUTCOMES:
        raise ValueError("outcome must be done, rolled_back or failed")
    run_id = str(d["id"])
    if not run_id.startswith("upd_") or len(run_id) > 40:
        raise ValueError("bad run id")
    steps = [[str(p)[:20], str(t)[:40]] for p, t in (d.get("steps") or [])][:40]
    err = d.get("error")
    return {"id": run_id, "from_version": str(d["from_version"])[:40],
            "to_version": str(d["to_version"])[:40], "to_seq": int(d["to_seq"]),
            "outcome": outcome, "failed_phase": (str(d["failed_phase"])[:20]
                                                 if d.get("failed_phase") else None),
            "error_scrubbed": scrub(str(err))[:500] if err else None, "steps_json": steps,
            "started_at": datetime.fromisoformat(str(d["started_at"])),
            "finished_at": datetime.fromisoformat(str(d["finished_at"]))}


def notice_body(values: Mapping[str, Any]) -> dict[str, Any]:
    """The Inbox body of a run that did not apply: versions and phase, no error text
    (the panel's Updates screen shows the scrubbed error)."""
    return {"run_id": values["id"], "from_version": values["from_version"],
            "to_version": values["to_version"], "to_seq": values["to_seq"],
            "failed_phase": values["failed_phase"]}


async def record(sessions: async_sessionmaker[AsyncSession], d: Mapping[str, Any]) -> str:
    """Upsert the run; a rolled-back or failed run also files one Inbox notice
    (``update.rolled_back`` / ``update.failed``, ADR 0082), once per run id."""
    values = row_from_json(d)
    async with sessions() as s, s.begin():
        stmt = insert(UpdateRunRow).values(**values)
        await s.execute(stmt.on_conflict_do_update(
            index_elements=[UpdateRunRow.id],
            set_={k: v for k, v in values.items() if k != "id"}))
        if values["outcome"] != "done":
            key = f"update:{values['id']}"
            seen = (await s.execute(select(InboxItemRow.id).where(
                InboxItemRow.dedupe_key == key).limit(1))).first()
            if seen is None:
                s.add(InboxItemRow(id=inbox_notice_id(), kind="notice",
                                   topic=f"update.{values['outcome']}", status="pending",
                                   body_json=notice_body(values), dedupe_key=key))
    return str(values["id"])


async def recent(sessions: async_sessionmaker[AsyncSession], limit: int = 20,
                 ) -> Sequence[UpdateRunRow]:
    async with sessions() as s:
        rows = (await s.execute(select(UpdateRunRow).order_by(
            UpdateRunRow.started_at.desc()).limit(min(limit, KEEP)))).scalars().all()
    return list(rows)
