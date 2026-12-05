"""Owner bot (ADR 0102): the owner's own Telegram bot pushes Inbox items and lets him
approve or reject them with signed, single-use buttons.

``register(ctx)`` (after ``modules.approvals``, before ``panel``) builds ``OwnerBot`` in
slot ``owner_bot`` and starts long polling in the app process (never in the worker).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_server.modules.owner_bot.botapi import BotApi, BotApiError
from selfmcp_server.modules.owner_bot.items import Item, Sources
from selfmcp_server.modules.owner_bot.service import OwnerBot, OwnerBotError
from selfmcp_server.modules.owner_bot.state import CLASSES, DEFAULTS, BotState, StateStore, lowers
from selfmcp_server.modules.owner_bot.tokens import MemoryTokenStore, VaultTokenStore

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["CLASSES", "DEFAULTS", "BotApi", "BotApiError", "BotState", "Item",
           "OwnerBot", "OwnerBotError", "OwnerBotSettings", "Sources", "StateStore",
           "get", "lowers", "register"]


class OwnerBotSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_TELEGRAM_", extra="ignore",
                                      frozen=True)

    enabled: bool = True
    # empty = https://api.telegram.org; tests: http://127.0.0.1:<port> (a fake Bot API)
    api_base: str = ""


def get(ctx: AppContext) -> OwnerBot | None:
    return getattr(ctx.services, "owner_bot", None)


def register(ctx: AppContext) -> None:
    cfg = OwnerBotSettings()
    if not cfg.enabled:
        return

    def approvals_module() -> Any:
        try:
            from selfmcp_server.modules.approvals import get_module

            return get_module(ctx)
        except (KeyError, ImportError):
            return None

    def connectors() -> Any:
        try:
            from selfmcp_server.connectors import get_module

            return get_module(ctx)
        except (KeyError, ImportError):
            return None

    def vault_service() -> Any:
        try:
            from selfmcp_server.modules.vault import get as vault_of

            vm = vault_of(ctx)
        except ImportError:
            return None
        return vm.service if vm is not None else None

    def vault_client() -> Any:
        return getattr(ctx.services, "vault", None)

    class _Tokens:
        """The vault when there is one; memory only with fakes (tests, dev)."""

        def __init__(self) -> None:
            self.mem = MemoryTokenStore()

        def _store(self) -> Any:
            client = vault_client()
            if client is not None:
                return VaultTokenStore(client)
            if ctx.settings.use_fakes:
                return self.mem
            return None

        async def get(self) -> str | None:
            s = self._store()
            return None if s is None else await s.get()

        async def put(self, token: str) -> None:
            s = self._store()
            if s is None:
                raise OwnerBotError("The vault is not running, so the bot token cannot be "
                                    "kept safely. Start the vault, then try again.")
            await s.put(token)

        async def forget(self) -> None:
            s = self._store()
            if s is not None:
                await s.forget()

    from selfmcp_server.auth.crypto import ServerKey

    try:
        from selfmcp_server.auth import get_service

        key = get_service(ctx).key
    except (KeyError, ImportError):
        key = ServerKey(ctx.settings.secrets_dir / "server.key")
    sources = Sources(
        subjects=lambda: getattr(approvals_module(), "subjects", None),
        requests=lambda: getattr(approvals_module(), "requests", None),
        outbox=lambda: ctx.services.outbox, connectors=connectors, vault=vault_service,
        inbox=lambda: getattr(ctx.services, "inbox", None))
    bot = OwnerBot(
        state=StateStore(None) if ctx.settings.use_fakes
        else StateStore.for_data_dir(ctx.settings.data_dir),
        tokens=_Tokens(), sources=sources,
        approvals=lambda: getattr(approvals_module(), "service", None),
        # lazy: the worker cannot read server.key (ADR 0051 #5) and never pushes or polls
        key=lambda: key.derive(b"selfmcp/telegram/v1"), public_url=ctx.settings.public_url,
        calllog=lambda: ctx.services.calllog, clock=ctx.clock, api_base=cfg.api_base)
    ctx.provide("owner_bot", bot)

    async def start() -> None:
        # one poller per install: Telegram allows a single getUpdates consumer per bot
        if ctx.process == "app" and not ctx.settings.use_fakes:
            bot.start()

    ctx.on_startup(start)
    ctx.on_shutdown(bot.stop)
