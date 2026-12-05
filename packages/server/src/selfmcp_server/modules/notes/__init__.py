"""Notes module (WS5): git-backed Markdown notes exposed as builtin ``notes_*`` tools."""

from __future__ import annotations

from typing import TYPE_CHECKING

from selfmcp_server.modules.notes.index import MemoryNoteIndex, NoteIndex, PgNoteIndex
from selfmcp_server.modules.notes.paths import PathError, PathValidator
from selfmcp_server.modules.notes.provider import NotesProvider, find_notes_provider
from selfmcp_server.modules.notes.service import NotesError, NotesService
from selfmcp_server.modules.notes.settings import NotesSettings

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

__all__ = ["NotesError", "NotesProvider", "NotesService", "NotesSettings", "PathError",
           "PathValidator", "build_service", "find_notes_provider", "register"]


def build_service(ctx: AppContext, settings: NotesSettings | None = None) -> NotesService:
    ns = settings or NotesSettings()
    use_memory = ns.index == "memory" or (ns.index == "auto" and ctx.settings.use_fakes)
    index: NoteIndex = MemoryNoteIndex() if use_memory else PgNoteIndex(ctx.engine)
    return NotesService(ns.dir or ctx.settings.notes_dir, index, settings=ns)


def register(ctx: AppContext) -> None:
    service = build_service(ctx)
    provider = NotesProvider(service)
    provider.public_url = ctx.settings.public_url
    provider.permissions = lambda: getattr(ctx.services, "permissions", None)  # ADR 0096
    ctx.add_builtin_provider(provider)
    ctx.on_startup(service.start)

    from selfmcp_server.modules.notes.cli import build_cli

    ctx.add_cli(build_cli(lambda: build_service(ctx)), "notes")
