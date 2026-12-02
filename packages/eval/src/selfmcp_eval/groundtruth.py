"""Ground-truth sources: hub ``tool_call`` rows and the fixture's call log."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.db.models.calllog import ToolCall
from selfmcp_eval.fixture.server import CONTROL_HEADER
from selfmcp_eval.observations import SERVICE_TOOLS, Execution, ObservedCall


def row_to_call(row: Any) -> ObservedCall:
    tool = str(row.tool)
    status = str(row.status)
    if tool in SERVICE_TOOLS:
        kind = "service"
    elif status == "hallucinated":
        kind = "unknown"
    else:
        kind = "upstream"
    return ObservedCall(
        tool=tool, kind=kind, status=status, source="calllog",  # type: ignore[arg-type]
        error_code=row.error_code, duration_ms=row.duration_ms, job_id=row.job_id,
        draft_id=row.draft_id, normalize_fixes=list(row.normalize_fixes or []))


async def read_tool_calls(engine: AsyncEngine, eval_run_id: str, *, settle_s: float = 1.5,
                          max_wait_s: float = 6.0) -> list[ObservedCall]:
    """Rows of one eval run, ordered. Waits until the batched writer (1 s flush) settles."""
    count_q = select(func.count()).select_from(ToolCall).where(
        ToolCall.eval_run_id == eval_run_id)
    waited, last = 0.0, -1
    while waited < max_wait_s:
        async with engine.connect() as conn:
            n = int((await conn.execute(count_q)).scalar_one())
        if n == last:
            break
        last = n
        await asyncio.sleep(settle_s)
        waited += settle_s
    q = (select(ToolCall).where(ToolCall.eval_run_id == eval_run_id)
         .order_by(ToolCall.ts, ToolCall.id))
    async with engine.connect() as conn:
        rows = (await conn.execute(q)).all()
    return [row_to_call(r) for r in rows]


class FixtureClient:
    """HTTP client for the fixture's control routes."""

    def __init__(self, base_url: str, timeout: float = 10.0,
                 control_token: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.headers = {CONTROL_HEADER: control_token} if control_token else {}

    def _get(self, path: str, **params: str) -> httpx.Response:
        r = httpx.get(f"{self.base_url}{path}", params=params or None, headers=self.headers,
                      timeout=self.timeout)
        r.raise_for_status()
        return r

    def healthy(self) -> bool:
        try:
            return httpx.get(f"{self.base_url}/healthz", timeout=self.timeout).status_code == 200
        except httpx.HTTPError:
            return False

    def services(self) -> list[dict[str, Any]]:
        return list(self._get("/_control/services").json())

    def reset(self, rename_after_calls: int | None = None) -> bool:
        """Clear the log; True when a rename was undone (``list_changed`` was sent)."""
        body = {} if rename_after_calls is None else {"rename_after_calls": rename_after_calls}
        r = httpx.post(f"{self.base_url}/_control/reset", json=body, headers=self.headers,
                       timeout=self.timeout)
        r.raise_for_status()
        return bool(r.json().get("restored"))

    def inflight(self) -> int:
        return int(self._get("/_control/inflight").json()["inflight"])

    def wait_idle(self, max_wait_s: float, poll_s: float = 0.25) -> bool:
        """Wait until no fixture call is still running (a slow job or a late send after
        the client exited). Returns False if calls were still running at the deadline."""
        deadline = time.monotonic() + max_wait_s
        while self.inflight() > 0:
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_s)
        return True

    def executions(self, run_tag: str | None = None) -> list[Execution]:
        params = {"run_tag": run_tag} if run_tag else {}
        return [Execution(tool=c["canonical"], ok=bool(c["ok"]), args=dict(c["args"]),
                          error_kind=c.get("error_kind"), duration_ms=int(c["duration_ms"]))
                for c in self._get("/_control/calls", **params).json()]
