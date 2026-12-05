"""Async jobs for long calls (ARCH §4.6, U11).

Every call races a soft deadline (25 s). If it is not done, a ``job`` row is created and
the same in-flight call keeps running in this process (hard timeout, default 15 min); its
scrubbed result is written to the row, so ``status(job_id)`` works from any process.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from datetime import timedelta
from typing import Any

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts import ToolResult
from selfmcp_core.ids import job_id as new_job_id
from selfmcp_core.scrub import default_scrubber
from selfmcp_server.gateway.store import GatewayStore, JobRecord

log = logging.getLogger(__name__)
Finalize = Callable[[ToolResult], ToolResult]


def result_to_json(r: ToolResult) -> dict[str, Any]:
    return {"content": r.content, "structured": r.structured, "is_error": r.is_error}


def result_from_json(d: dict[str, Any]) -> ToolResult:
    return ToolResult(content=list(d.get("content") or []), structured=d.get("structured"),
                      is_error=bool(d.get("is_error")))


class JobManager:
    def __init__(self, store: GatewayStore, *, soft_deadline_s: float = 25.0,
                 hard_timeout_s: float = 900.0, ttl: timedelta = timedelta(hours=24),
                 clock: Clock = system_clock) -> None:
        self.store = store
        self.soft_deadline_s = soft_deadline_s
        self.hard_timeout_s = hard_timeout_s
        self.ttl = ttl
        self.clock = clock
        self._tasks: set[asyncio.Task[Any]] = set()

    async def run(self, coro: Coroutine[Any, Any, ToolResult], *, call_id: str,
                  exposed_name: str, connection_id: uuid.UUID | None,
                  finalize: Finalize, soft_deadline_s: float | None = None,
                  principal_id: str | None = None,
                  on_task: Callable[[asyncio.Task[Any]], None] | None = None,
                  ) -> tuple[ToolResult | None, str | None]:
        """Returns ``(result, None)`` when done in time, else ``(None, job_id)``.
        Exceptions raised within the soft deadline propagate to the caller. ``on_task``
        gets the call's task at once (a guest call registers it with the link registry,
        so a revoke cancels it in the foreground and in the background, G22)."""
        task: asyncio.Task[ToolResult] = asyncio.ensure_future(
            asyncio.wait_for(coro, self.hard_timeout_s))
        if on_task is not None:
            on_task(task)
        soft = self.soft_deadline_s if soft_deadline_s is None else soft_deadline_s
        done, _ = await asyncio.wait({task}, timeout=soft)
        if done:
            if task.cancelled():
                return ToolResult.text("Error (cancelled): the call was cancelled before "
                                       "it finished.", structured={"error": "cancelled"},
                                       is_error=True), None
            return task.result(), None
        now = self.clock.now()
        jid = new_job_id()
        await self.store.create_job(JobRecord(
            id=jid, call_id=call_id, exposed_name=exposed_name, connection_id=connection_id,
            status="running", created_at=now, expires_at=now + self.ttl,
            principal_id=principal_id))
        waiter = asyncio.get_running_loop().create_task(self._complete(jid, task, finalize))
        self._tasks.add(waiter)
        waiter.add_done_callback(self._tasks.discard)
        log.info("call became a job", extra={"fields": {"job_id": jid, "tool": exposed_name,
                                                         "call_id": call_id}})
        return None, jid

    async def _complete(self, jid: str, task: asyncio.Task[ToolResult],
                        finalize: Finalize) -> None:
        status, result, error = "ok", None, None
        try:
            res = finalize(await task)
            status = "error" if res.is_error else "ok"
            result = result_to_json(res)
        except TimeoutError:
            status, error = "timeout", f"no result after {int(self.hard_timeout_s)} s"
        except asyncio.CancelledError:
            # Graceful shutdown/restart: the same answer as a crash (ARCH §5.7, F3).
            status, error = "interrupted", "interrupted (server shutting down)"
        except Exception as exc:
            status, error = "error", f"{type(exc).__name__}: {exc}"
        if error is not None:
            error = default_scrubber.scrub(error)[:1000]
        try:
            await self.store.finish_job(jid, status, result=result, error=error,
                                        finished_at=self.clock.now())
        except Exception:
            log.exception("could not store job result", extra={"fields": {"job_id": jid}})

    async def get(self, job_id: str) -> JobRecord | None:
        return await self.store.get_job(job_id)

    async def wait_all(self) -> None:
        """Test helper: wait for in-flight jobs to be stored."""
        if self._tasks:
            await asyncio.wait(set(self._tasks))

    async def shutdown(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        for t in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


Runner = Callable[[], Awaitable[ToolResult]]
