"""Files store module (WS-Files, PLAN M4; ARCH §4.12; ADR 0050 #9, ADR 0053).

``register(ctx)``: ``DiskFileStore`` in slot ``files`` (Postgres rows, in-memory with fakes),
the signed download route ``GET /files/<id>``, a daily GC job (worker) and
``selfmcp files gc|save|url``.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_server.modules.files.store import (
    DiskFileStore,
    FileIndex,
    MemoryFileIndex,
    SqlFileIndex,
    clean_mime,
    clean_name,
    load_or_create_key,
)

if TYPE_CHECKING:
    import typer

    from selfmcp_server.app import AppContext

__all__ = ["DiskFileStore", "FilesSettings", "MemoryFileIndex", "SqlFileIndex",
           "build_store", "clean_mime", "clean_name", "get_store", "load_or_create_key",
           "register"]

log = logging.getLogger(__name__)
T = TypeVar("T")
_STORES: weakref.WeakKeyDictionary[AppContext, DiskFileStore] = weakref.WeakKeyDictionary()


class FilesSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_FILES_", extra="ignore",
                                      frozen=True)

    index: Literal["auto", "postgres", "memory"] = "auto"
    key_file: Path | None = None  # default <secrets>/files.key
    gc_cron: str = "17 4 * * *"  # daily, worker
    schedule: bool = True


def get_store(ctx: AppContext) -> DiskFileStore | None:
    return _STORES.get(ctx)


def build_store(ctx: AppContext, settings: FilesSettings | None = None) -> DiskFileStore:
    s = settings or FilesSettings()
    memory = s.index == "memory" or (s.index == "auto" and ctx.settings.use_fakes)
    index: FileIndex = MemoryFileIndex() if memory else SqlFileIndex(lambda: ctx.sessions)
    key_file = s.key_file or ctx.settings.secrets_dir / "files.key"
    return DiskFileStore(ctx.settings.data_dir, lambda: load_or_create_key(key_file), index,
                         clock=ctx.clock)


def register(ctx: AppContext) -> None:
    from selfmcp_server.modules.files.routes import build_router
    from selfmcp_server.modules.skills import provide_slot

    settings = FilesSettings()
    store = build_store(ctx, settings)
    _STORES[ctx] = store
    provide_slot(ctx, "files", store)
    ctx.include_router(build_router(lambda: store))
    if settings.schedule and not ctx.settings.use_fakes and ctx.settings.env != "test":

        @ctx.jobs.periodic(cron=settings.gc_cron, periodic_id="files.gc")
        @ctx.jobs.task(name="files.gc", queue="maintenance")
        async def files_gc(timestamp: int) -> None:
            rep = await store.gc(ctx.clock.now())
            log.info("files gc", extra={"fields": {"removed": rep.removed,
                                                   "freed_bytes": rep.freed_bytes}})

    ctx.add_cli(_cli(ctx, settings), "files")


def _cli(ctx: AppContext, settings: FilesSettings) -> typer.Typer:
    import typer

    app = typer.Typer(no_args_is_help=True, help="Files store (large results, attachments).")

    def _run(coro_fn: Callable[[DiskFileStore], Awaitable[T]]) -> T:
        async def run() -> T:
            try:
                return await coro_fn(build_store(ctx, settings))
            finally:
                if ctx._engine is not None:
                    await ctx._engine.dispose()
        return asyncio.run(run())

    @app.command("gc")
    def gc() -> None:
        """Remove files past their 30 days that were not saved."""
        rep = _run(lambda st: st.gc(ctx.clock.now()))
        typer.echo(f"removed {rep.removed} files ({rep.freed_bytes} bytes); "
                   f"{rep.kept_saved} saved files kept")

    @app.command("save")
    def save(file_id: str) -> None:
        """Keep a file forever (it is no longer collected)."""
        _run(lambda st: st.save(file_id))
        typer.echo(f"{file_id} saved")

    @app.command("url")
    def url(file_id: str, hours: int = 24, download: bool = False) -> None:
        """Print a signed URL (max 7 days)."""
        rel = _run(lambda st: st.signed_url(
            file_id, ttl=timedelta(hours=hours),
            disposition="attachment" if download else "inline"))
        typer.echo(ctx.settings.public_url.rstrip("/") + rel)

    return app
