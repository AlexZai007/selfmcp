"""Call log (WS6): batched writer, args hash, scrub on persist, usage feed, stats CLI."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

from selfmcp_server.calllog.hashing import ArgsHasher, hasher_from
from selfmcp_server.calllog.settings import CallLogSettings, resolve_store
from selfmcp_server.calllog.writer import MemoryCallLog, PgCallLog, ensure_partitions

if TYPE_CHECKING:
    from selfmcp_core.settings import Settings
    from selfmcp_server.app import AppContext

__all__ = ["ArgsHasher", "MemoryCallLog", "PgCallLog", "args_hasher", "register"]

log = logging.getLogger(__name__)
_HASHERS: dict[tuple[str, str], ArgsHasher] = {}


def args_hasher(settings: Settings, mine: CallLogSettings | None = None) -> ArgsHasher:
    """Process-wide hasher for ``CallRecord.args_hash`` (one key per data dir)."""
    mine = mine or CallLogSettings()
    key_file = mine.key_file or settings.secrets_dir / "calllog.key"
    key_value = mine.hmac_key.get_secret_value() if mine.hmac_key else None
    cache_key = (str(key_file), key_value or "")
    if cache_key not in _HASHERS:
        _HASHERS[cache_key] = hasher_from(key_value, key_file)
    return _HASHERS[cache_key]


def register(ctx: AppContext) -> None:
    from selfmcp_server.calllog.cli import build

    mine = CallLogSettings()
    group, stats_cmd = build(ctx)
    ctx.add_cli(group, "calllog")
    ctx.add_cli_command(stats_cmd, "stats")

    mode = resolve_store(ctx.settings, mine)
    if mode == "fakes":
        return  # SELFMCP_USE_FAKES: the FakeCallLog fills the slot
    if mode == "memory":
        ctx.provide("calllog", MemoryCallLog())
        return

    writer = PgCallLog(lambda: ctx.engine, flush_interval_s=mine.flush_interval_s,
                       batch_size=mine.batch_size, max_buffer=mine.max_buffer)
    ctx.provide("calllog", writer)
    maintenance: list[asyncio.Task[None]] = []

    async def maintain() -> None:
        while True:
            try:
                await ensure_partitions(ctx.engine, mine.partition_months_ahead)
            except Exception:
                log.warning("call log: partition maintenance failed", exc_info=True)
            await asyncio.sleep(mine.maintenance_interval_s)

    async def startup() -> None:
        await writer.start()
        maintenance.append(asyncio.get_running_loop().create_task(maintain()))

    async def shutdown() -> None:
        for task in maintenance:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        maintenance.clear()
        await writer.stop()

    ctx.on_startup(startup)
    ctx.on_shutdown(shutdown)
