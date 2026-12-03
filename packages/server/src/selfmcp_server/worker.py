"""Background worker: procrastinate tasks registered by modules via ``ctx.jobs``."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from selfmcp_server.app import AppContext


async def run_worker_async(ctx: AppContext, *, queues: Sequence[str] | None = None,
                           concurrency: int = 1) -> None:
    ctx.process = "worker"
    for hook in ctx.startup:
        await hook()
    try:
        async with ctx.jobs.open_async():
            if queues:
                await ctx.jobs.run_worker_async(queues=list(queues), concurrency=concurrency)
            else:  # all queues
                await ctx.jobs.run_worker_async(concurrency=concurrency)
    finally:
        for hook in reversed(ctx.shutdown):
            await hook()
        if ctx._engine is not None:
            await ctx._engine.dispose()


def run_worker(ctx: AppContext, *, queues: Sequence[str] | None = None,
               concurrency: int = 1) -> None:
    asyncio.run(run_worker_async(ctx, queues=queues, concurrency=concurrency))
