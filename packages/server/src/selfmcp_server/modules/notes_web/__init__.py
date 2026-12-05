"""Notes web viewer ``/notes/*`` and owner git remote ``/git/notes.git`` (WS-Files, PLAN M4;
ARCH §8.1, §8.4; ADR 0050 #10, ADR 0053).

``register(ctx)`` must run after ``modules.notes`` and ``panel``: the viewer's routes go
through the panel's request checks; both parts use the notes module's ``NotesService``
(found among the builtin providers) and its single-writer lock.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from pydantic_settings import BaseSettings, SettingsConfigDict

from selfmcp_core.contracts import Principal
from selfmcp_core.contracts.notes_git import GIT_PATH

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext
    from selfmcp_server.modules.notes.service import NotesService

__all__ = ["NotesWebSettings", "notes_service", "register"]

log = logging.getLogger(__name__)


class NotesWebSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_NOTES_WEB_", extra="ignore",
                                      frozen=True)

    viewer: bool = True
    git_remote: bool = True
    git_timeout_s: float = 300.0
    # ADR 0097: public read-only links. On = the owner MAY make one in the panel; no link
    # exists until then. Off = no /p/ page and no way to make one.
    public_links: bool = True


def notes_service(ctx: AppContext) -> NotesService | None:
    from selfmcp_server.modules.notes import find_notes_provider

    p = find_notes_provider(ctx.services.builtin_providers)  # may be wrapped (NotesGuard)
    return p.service if p is not None else None


def push_log_path(ctx: AppContext) -> Any:
    return ctx.settings.data_dir / "notes-git" / "pushed-commits"


def register(ctx: AppContext) -> None:
    settings = NotesWebSettings()
    if settings.viewer:
        _register_viewer(ctx, settings)
    if settings.git_remote:
        _register_git(ctx, settings)
        from selfmcp_server.modules.notes_web.cli import build_cli

        ctx.add_cli(build_cli(ctx), "notes-git")


def public_links_path(ctx: AppContext) -> Any:
    return ctx.settings.data_dir / "notes-public" / "links.json"


def _register_viewer(ctx: AppContext, settings: NotesWebSettings) -> None:
    try:
        from selfmcp_server.panel import get_panel

        panel = get_panel(ctx)
    except (ImportError, KeyError):
        log.warning("notes viewer needs the panel module; /notes/* not mounted")
        return
    from selfmcp_server.modules.notes_web.owner_ops import OwnerNotes
    from selfmcp_server.modules.notes_web.public import PublicLinks
    from selfmcp_server.modules.notes_web.viewer import NotesViewer

    cache: dict[str, OwnerNotes] = {}

    async def carry(moved: list[tuple[str, str]]) -> None:
        """A panel move keeps the guest mark of a note (M7 provenance, G18)."""
        prov = panel.d.provenance
        if prov is None:
            return
        for src, dst in moved:
            await prov.carry(src, dst)

    def owner_notes() -> OwnerNotes | None:
        svc = notes_service(ctx)
        if svc is None:
            return None
        if "x" not in cache or cache["x"].s is not svc:
            from selfmcp_server.modules.notes_web.push_log import PushLog

            cache["x"] = OwnerNotes(svc, push_log=PushLog(push_log_path(ctx)),
                                    on_moved=carry)
        return cache["x"]

    store = PublicLinks(public_links_path(ctx), clock=lambda: panel.d.clock.now()) \
        if settings.public_links else None
    viewer = NotesViewer(panel, owner_notes, public_store=lambda: store)
    if panel.d.notes is None:
        panel.d.notes = owner_notes  # the Home dashboard's notes card (ADR 0101)
    ctx.include_router(viewer.mount())
    if store is not None:
        from selfmcp_server.modules.notes_web.public_pages import PublicPages

        ctx.include_router(PublicPages(lambda: store, owner_notes, viewer.env,
                                       panel.client_ip).mount())


def _register_git(ctx: AppContext, settings: NotesWebSettings) -> None:
    import asyncio

    from selfmcp_server.modules.notes.settings import NotesSettings
    from selfmcp_server.modules.notes_web.git_remote import GitRemote

    async def verify(token: str) -> Principal | None:
        verifier: Any = ctx.services.token_verifier
        if verifier is None:
            return None
        for_git = getattr(verifier, "for_git", None)  # the front refuses {git} tokens
        at = await (for_git() if for_git is not None else verifier).verify_token(token)
        if at is None or not at.claims:
            return None
        p = at.claims.get("principal")
        return p if isinstance(p, Principal) else None

    def svc() -> NotesService:
        s = notes_service(ctx)
        if s is None:
            raise RuntimeError("notes module is not registered")
        return s

    _fallback = asyncio.Lock()

    def lock() -> asyncio.Lock:
        s = notes_service(ctx)
        return s.lock if s is not None else _fallback

    async def head() -> str | None:
        s = svc()
        await s.start()
        return await s.git.head()

    async def after_push() -> None:
        await svc().reindex()

    from selfmcp_server.modules.notes_web.push_log import PushLog

    push_log = PushLog(push_log_path(ctx))

    async def on_push(before: str | None, after: str | None) -> None:
        await push_log.record(svc().git, before, after)

    remote = GitRemote(root=lambda: svc().root, hooks=ctx.settings.data_dir / "notes-git"
                       / "hooks", verify=verify, lock=lock, after_push=after_push, head=head,
                       git_bin=NotesSettings().git_bin, timeout_s=settings.git_timeout_s,
                       on_push=on_push)
    ctx.mount(GIT_PATH, remote)
