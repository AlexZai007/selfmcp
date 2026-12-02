"""``selfmcp stats``: top tools, errors, latency by client family (ARCH §12.1)."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

OK_STATUSES = ("ok", "pending_confirmation", "running")
_SPAN = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def parse_since(value: str) -> timedelta:
    """``7d``, ``24h``, ``30m``, ``2w``, ``90s`` -> timedelta."""
    m = _SPAN.match(value)
    if not m:
        raise ValueError(f"bad duration {value!r} (use e.g. 7d, 24h, 30m)")
    return timedelta(**{_UNITS[m.group(2)]: int(m.group(1))})


@dataclass
class Stats:
    since: datetime
    total: int = 0
    top_tools: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    by_family: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["since"] = self.since.isoformat()
        return d


async def collect(engine: AsyncEngine, since: datetime, *, limit: int = 10,
                  include_eval: bool = False) -> Stats:
    cond = "ts >= :since" + ("" if include_eval else " AND eval_run_id IS NULL")
    p = {"since": since, "limit": limit, "ok": list(OK_STATUSES)}
    st = Stats(since=since)
    async with engine.connect() as conn:
        st.total = int((await conn.execute(
            text(f"SELECT count(*) FROM tool_call WHERE {cond}"), p)).scalar_one())  # noqa: S608
        rows = await conn.execute(text(
            f"SELECT tool, count(*) AS calls,"  # noqa: S608
            f" count(*) FILTER (WHERE status <> ALL(:ok)) AS errors"
            f" FROM tool_call WHERE {cond} GROUP BY tool"
            f" ORDER BY calls DESC, tool LIMIT :limit"), p)
        st.top_tools = [dict(r._mapping) for r in rows]
        rows = await conn.execute(text(
            f"SELECT status, coalesce(error_code, '') AS error_code, tool, count(*) AS n"  # noqa: S608
            f" FROM tool_call WHERE {cond} AND status <> ALL(:ok)"
            f" GROUP BY status, error_code, tool ORDER BY n DESC, tool LIMIT :limit"), p)
        st.errors = [dict(r._mapping) for r in rows]
        rows = await conn.execute(text(
            f"SELECT client_family, count(*) AS calls,"  # noqa: S608
            f" percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) AS p50_ms,"
            f" percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95_ms"
            f" FROM tool_call WHERE {cond} GROUP BY client_family ORDER BY calls DESC"), p)
        st.by_family = [{**dict(r._mapping), "p50_ms": round(float(r.p50_ms or 0), 1),
                         "p95_ms": round(float(r.p95_ms or 0), 1)} for r in rows]
    return st


def render(st: Stats) -> str:
    lines = [f"Tool calls since {st.since:%Y-%m-%d %H:%M} UTC: {st.total}", "",
             "Top tools:"]
    lines += [f"  {r['calls']:>7}  {r['errors']:>5} err  {r['tool']}" for r in st.top_tools]
    lines += ["", "Errors:"]
    lines += [f"  {r['n']:>7}  {r['status']}{'/' + r['error_code'] if r['error_code'] else ''}"
              f"  {r['tool']}" for r in st.errors] or ["  none"]
    lines += ["", "Latency by client family (ms):"]
    lines += [f"  {r['client_family']:<12} calls {r['calls']:>7}  p50 {r['p50_ms']:>8}"
              f"  p95 {r['p95_ms']:>8}" for r in st.by_family]
    return "\n".join(lines)
