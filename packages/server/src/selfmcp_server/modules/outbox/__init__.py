"""Outbox (WS-Gateway, M3): send-effect and taint-held calls become drafts; a draft goes
out only with the owner's human factor (ADR 0041)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from selfmcp_server.modules.outbox.crypto import (
    FILE_KEY_ID,
    VAULT_KEY_ID,
    DraftSealer,
    FileSealer,
    Sealer,
    Sealers,
    VaultSealer,
    load_key,
)
from selfmcp_server.modules.outbox.inbox import MemoryInbox, PgInbox
from selfmcp_server.modules.outbox.ledger import FileLedger, MemoryLedger, SendLedger
from selfmcp_server.modules.outbox.service import (
    ApprovalRequired,
    DraftExecutor,
    OutboxService,
    pending_result,
    pending_text,
)
from selfmcp_server.modules.outbox.settings import OutboxSettings
from selfmcp_server.modules.outbox.store import MemoryDraftStore, PgDraftStore

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["ApprovalRequired", "DraftExecutor", "OutboxService", "build_service",
           "pending_result", "pending_text", "register"]

log = logging.getLogger(__name__)
CLI_PROFILES = ("dev", "test")


def _slot(ctx: AppContext, name: str) -> Any:
    return getattr(ctx.services, name, None)


def _approvals(ctx: AppContext) -> Any:
    """The ``ApprovalService``: the ``approvals`` slot, else the approvals module's own
    record (it may register after this module and may not fill the slot)."""
    svc = _slot(ctx, "approvals")
    if svc is not None:
        return svc
    try:
        from selfmcp_server.modules.approvals import get_module

        return get_module(ctx).service
    except (ImportError, KeyError):
        return None


def _vault(ctx: AppContext) -> Any:
    """The vaultd client: the ``vault`` slot, else the vault module's client."""
    client = _slot(ctx, "vault")
    if client is not None:
        return client
    try:
        from selfmcp_server.modules.vault import get

        module = get(ctx)
    except ImportError:
        return None
    return module.client if module is not None else None


def _notifier(ctx: AppContext) -> Any:
    # notify sinks live in the connectors module (ADR 0035); absent in builds without it
    try:
        from selfmcp_server.connectors import get_module

        return get_module(ctx).notify
    except (ImportError, KeyError):
        return None


def build_service(ctx: AppContext, *, memory: bool) -> OutboxService:
    mine = OutboxSettings()
    key_value = mine.key.get_secret_value() if mine.key else None
    key_file = mine.key_file or ctx.settings.secrets_dir / "outbox.key"

    def executor() -> DraftExecutor | None:
        d: Any = ctx.services.dispatcher
        return d if d is not None and hasattr(d, "execute_draft") else None

    file_sealer = FileSealer(Sealer(lambda: load_key(key_value, key_file)))
    vault_sealer = VaultSealer(lambda: _vault(ctx))

    def primary() -> DraftSealer:
        if mine.seal == "vaultd" or (mine.seal == "auto" and _vault(ctx) is not None):
            return vault_sealer
        return file_sealer

    def base_url() -> str | None:
        on = mine.approve_links == "on" or (mine.approve_links == "auto"
                                            and _approvals(ctx) is not None)
        return ctx.settings.public_url if on else None

    # Factor-free CLI approval exists only in the dev and test profiles. Elsewhere the
    # switch is ignored (a process environment is not the owner): the CLI asks for an
    # authenticator code and goes through the approvals service like the page does.
    allow_cli = ctx.settings.env in CLI_PROFILES and mine.allow_cli is not False
    if mine.allow_cli and not allow_cli:
        log.warning("SELFMCP_OUTBOX_ALLOW_CLI is ignored outside the dev and test profiles")
    ledger: SendLedger = (MemoryLedger() if memory else FileLedger(
        mine.ledger_dir or ctx.settings.data_dir / "outbox" / "sent"))
    store = MemoryDraftStore() if memory else PgDraftStore(lambda: ctx.engine)
    return OutboxService(
        store, Sealers(primary, {FILE_KEY_ID: file_sealer, VAULT_KEY_ID: vault_sealer}),
        executor=executor, ttl=timedelta(seconds=mine.ttl_s),
        preview_chars=mine.preview_chars, clock=ctx.clock,
        send_timeout=timedelta(seconds=mine.send_timeout_s),
        approve_truncated=mine.approve_truncated,
        approvals=lambda: _approvals(ctx), allow_cli=allow_cli,
        approve_base_url=base_url, ledger=ledger, notifier=lambda: _notifier(ctx),
        inbox=lambda: _slot(ctx, "inbox"),
        expiring_notice=timedelta(seconds=mine.expiring_notice_s), dedupe=mine.dedupe)


def _mode(store: str, use_fakes: bool) -> str:
    """auto -> postgres, or defer to the fakes when SELFMCP_USE_FAKES=1."""
    if store == "auto":
        return "fakes" if use_fakes else "postgres"
    return store


def register(ctx: AppContext) -> None:
    from selfmcp_server.modules.outbox.cli import build

    ctx.add_cli(build(ctx), "outbox")
    mine = OutboxSettings()
    mode = _mode(mine.store, ctx.settings.use_fakes)
    if mode == "fakes":
        return
    svc = build_service(ctx, memory=mode == "memory")
    ctx.provide("outbox", svc)
    if _slot(ctx, "inbox") is None and "inbox" in type(ctx.services).__dataclass_fields__:
        # Notices (draft expiring / expired, new network, ...) for the panel Inbox.
        ctx.provide("inbox", MemoryInbox(clock=ctx.clock) if mode == "memory"
                    else PgInbox(lambda: ctx.engine, clock=ctx.clock))
    ctx.on_shutdown(svc.close)  # sends in flight end as ``interrupted``, never ``sending``
    if mine.sweep_s <= 0:
        return  # ``selfmcp outbox sweep`` runs a pass by hand
    task: asyncio.Task[None] | None = None

    async def loop() -> None:
        while True:
            await asyncio.sleep(mine.sweep_s)
            try:
                await svc.sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("outbox sweep failed", exc_info=True)

    async def startup() -> None:
        nonlocal task
        if ctx.process != "app":
            return  # one expiry loop per install (the worker sets this before startup)
        task = asyncio.get_running_loop().create_task(loop(), name="outbox-sweep")

    async def shutdown() -> None:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    ctx.on_startup(startup)
    ctx.on_shutdown(shutdown)
