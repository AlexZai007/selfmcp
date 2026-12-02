"""Outbox stub (WS4): send-effect calls become drafts, approved via ``selfmcp outbox``."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from selfmcp_server.modules.outbox.crypto import Sealer, load_key
from selfmcp_server.modules.outbox.service import (
    DraftExecutor,
    OutboxService,
    pending_result,
    pending_text,
)
from selfmcp_server.modules.outbox.settings import OutboxSettings
from selfmcp_server.modules.outbox.store import MemoryDraftStore, PgDraftStore

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["DraftExecutor", "OutboxService", "build_service", "pending_result",
           "pending_text", "register"]


def build_service(ctx: AppContext, *, memory: bool) -> OutboxService:
    mine = OutboxSettings()
    key_value = mine.key.get_secret_value() if mine.key else None
    key_file = mine.key_file or ctx.settings.secrets_dir / "outbox.key"

    def executor() -> DraftExecutor | None:
        d: Any = ctx.services.dispatcher
        return d if d is not None and hasattr(d, "execute_draft") else None

    store = MemoryDraftStore() if memory else PgDraftStore(lambda: ctx.engine)
    return OutboxService(store, Sealer(lambda: load_key(key_value, key_file)), executor=executor,
                         ttl=timedelta(seconds=mine.ttl_s), preview_chars=mine.preview_chars,
                         clock=ctx.clock)


def _mode(store: str, use_fakes: bool) -> str:
    """auto -> postgres, or defer to the fakes when SELFMCP_USE_FAKES=1."""
    if store == "auto":
        return "fakes" if use_fakes else "postgres"
    return store


def register(ctx: AppContext) -> None:
    from selfmcp_server.modules.outbox.cli import build

    ctx.add_cli(build(ctx), "outbox")
    mode = _mode(OutboxSettings().store, ctx.settings.use_fakes)
    if mode == "fakes":
        return
    ctx.provide("outbox", build_service(ctx, memory=mode == "memory"))
