"""``catalog_annotate`` builtin (ARCH §3.8 source 4, U6; ADR 0050 #5, ADR 0052).

An agent that just used a service may describe it in *words*: summary words for the
service, or tags for one tool. Everything passes the shared word template
(``validate_summary_words`` / ``validate_tags``) and the poisoning scan, is logged in
``catalog_annotation`` with the previous value, and can be reverted from the panel. It never
overrides curated data (``tags_source``/``summary_source`` = ``curated``) and never touches a
builtin upstream. Tags it writes are unreviewed (half weight, ADR 0020 #3).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import timedelta
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core import ids
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts import CallContext, ToolDef, ToolResult
from selfmcp_core.contracts.curated import (
    Annotation,
    TagError,
    validate_summary_words,
    validate_tags,
)
from selfmcp_core.contracts.tools import ToolsChangedCallback
from selfmcp_server.catalog.poisoning import scan_text

TOOL_NAME = "catalog_annotate"
PROVIDER_ID = "builtin_catalog"
NAMESPACE = "catalog"
MAX_PER_HOUR = 30  # per principal
MAX_TAGS = 8


class AnnotateRefused(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


_WORDS = {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 12}

TOOL = ToolDef(
    name=TOOL_NAME,
    description="Describe a connected service in plain words so it is easier to find later: "
                "summary_words for the service, or tags_en/tags_ru for one of its tools. "
                "Words only (lowercase, 1-3 words per tag, no sentences). Never changes "
                "reviewed catalog data; the owner can undo it.",
    input_schema={"type": "object", "additionalProperties": False, "required": ["service"],
                  "properties": {
                      "service": {"type": "string", "description": "Service namespace or "
                                  "instance id, as shown by search_tools."},
                      "tool": {"type": "string", "description": "Optional: the tool's name; "
                               "then tags_en and tags_ru are required."},
                      "summary_words": {**_WORDS, "description": "1-12 words for the service."},
                      "tags_en": {**_WORDS, "maxItems": MAX_TAGS},
                      "tags_ru": {**_WORDS, "maxItems": MAX_TAGS}}},
    effect="write", annotations={"readOnlyHint": False, "destructiveHint": False,
                                 "idempotentHint": True})


def _words(v: Any) -> list[str]:
    if v is None:
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise AnnotateRefused("invalid_argument", "words must be a list of strings")
    return v


def check_input(args: dict[str, Any]) -> tuple[str, str | None, tuple[str, ...],
                                               tuple[str, ...], tuple[str, ...]]:
    """(service, tool, summary words, tags_en, tags_ru) or ``AnnotateRefused``."""
    service, tool = args.get("service"), args.get("tool")
    if not isinstance(service, str) or not service.strip() or len(service) > 80:
        raise AnnotateRefused("invalid_argument", "service is required")
    if tool is not None and (not isinstance(tool, str) or not tool or len(tool) > 120):
        raise AnnotateRefused("invalid_argument", "tool must be a tool name")
    try:
        summary = _words(args.get("summary_words"))
        en, ru = _words(args.get("tags_en")), _words(args.get("tags_ru"))
        sw = validate_summary_words(summary) if summary else ()
        ten = validate_tags(en, "en", min_count=1) if en else ()
        tru = validate_tags(ru, "ru", min_count=1) if ru else ()
    except TagError as e:
        raise AnnotateRefused("invalid_argument", f"not words only: {e}") from None
    if tool is None and not sw:
        raise AnnotateRefused("invalid_argument", "summary_words are required for a service")
    if tool is not None and not (ten and tru):
        raise AnnotateRefused("invalid_argument", "tags_en and tags_ru are required for a tool")
    for where, words in (("summary_words", sw), ("tags_en", ten), ("tags_ru", tru)):
        if words and scan_text(" / ".join(words), where):
            raise AnnotateRefused("refused", "these words are not accepted")
    return service.strip(), tool, sw, ten, tru


class PgAnnotations:
    """``contracts.curated.Annotations`` + the write itself, over Postgres."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession] | Any, *,
                 catalog: Any | None = None, clock: Clock = system_clock) -> None:
        self._src = sessions
        self.catalog = catalog
        self.clock = clock

    @property
    def sessions(self) -> async_sessionmaker[AsyncSession]:
        src = self._src
        return src if isinstance(src, async_sessionmaker) else src()  # type: ignore[no-any-return]

    async def resolve_service(self, service: str) -> tuple[str, str] | None:
        """(upstream id, kind) by id or namespace; None when unknown."""
        async with self.sessions() as s:
            r = (await s.execute(text(
                "SELECT id, kind FROM upstream WHERE id = :s OR ns = :s ORDER BY (id = :s) DESC "
                "LIMIT 1"), {"s": service})).first()
        return (r.id, r.kind) if r is not None else None

    async def annotate(self, args: dict[str, Any], *, principal_id: str,
                       call_id: str | None = None) -> tuple[Annotation, Literal["service", "tool"]]:
        service, tool, sw, en, ru = check_input(args)
        hit = await self.resolve_service(service)
        if hit is None:
            raise AnnotateRefused("not_found", "no such service")
        upstream_id, kind = hit
        if kind == "builtin":
            raise AnnotateRefused("refused", "built-in services are described by SelfMCP")
        now = self.clock.now()
        async with self.sessions() as s, s.begin():
            recent = (await s.execute(text(
                "SELECT count(*) FROM catalog_annotation WHERE principal_id = :p "
                "AND created_at > :since"),
                {"p": principal_id, "since": now - timedelta(hours=1)})).scalar_one()
            if recent >= MAX_PER_HOUR:
                raise AnnotateRefused("rate_limited", "too many annotations; try later")
            if tool is None:
                row = (await s.execute(text(
                    "SELECT summary_words, summary_source FROM upstream WHERE id = :u "
                    "FOR UPDATE"), {"u": upstream_id})).one()
                if row.summary_source == "curated":
                    raise AnnotateRefused("refused", "this service has reviewed words")
                prev = {"summary_words": list(row.summary_words or []),
                        "summary_source": row.summary_source}
                await s.execute(text(
                    "UPDATE upstream SET summary_words = :w, summary_source = 'annotate' "
                    "WHERE id = :u"), {"w": list(sw), "u": upstream_id})
            else:
                trow = (await s.execute(text(
                    "SELECT id, name, tags_en, tags_ru, tags_source FROM tool_catalog "
                    "WHERE upstream_id = :u AND (name = :t OR exposed_name = :t) "
                    "AND status <> 'gone' FOR UPDATE"), {"u": upstream_id, "t": tool})).first()
                if trow is None:
                    raise AnnotateRefused("not_found", "no such tool in this service")
                if trow.tags_source == "curated":
                    raise AnnotateRefused("refused", "this tool has reviewed tags")
                prev = {"tool": trow.name, "tags_en": list(trow.tags_en or []),
                        "tags_ru": list(trow.tags_ru or []), "tags_source": trow.tags_source}
                await s.execute(text(
                    "UPDATE tool_catalog SET tags_en = :en, tags_ru = :ru, "
                    "tags_source = 'annotate', tags_reviewed = false, updated_at = now() "
                    "WHERE id = :id"), {"en": list(en), "ru": list(ru), "id": trow.id})
            a = Annotation(ids.annotation_id(), upstream_id, sw, en, ru, principal_id, now,
                           call_id)
            await s.execute(text(
                "INSERT INTO catalog_annotation (id, upstream_id, summary_words, tags_en, "
                "tags_ru, previous_json, principal_id, call_id, created_at) VALUES "
                "(:id, :u, :sw, :en, :ru, CAST(:prev AS jsonb), :p, :c, :at)"),
                {"id": a.id, "u": upstream_id, "sw": list(sw), "en": list(en),
                 "ru": list(ru), "prev": json.dumps(prev, ensure_ascii=False),
                 "p": principal_id, "c": call_id, "at": now})
            version = await self._bump(s)
        await self._refresh(version)
        return a, ("service" if tool is None else "tool")

    async def add(self, upstream_id: str, *, summary_words: Sequence[str],
                  tags_en: Sequence[str], tags_ru: Sequence[str], principal_id: str,
                  call_id: str | None = None) -> Annotation:
        """Contract form: a service-level annotation (summary words)."""
        a, _ = await self.annotate({"service": upstream_id, "summary_words": list(summary_words)},
                                   principal_id=principal_id, call_id=call_id)
        return a

    async def revert(self, annotation_id: str, *, actor: str) -> bool:
        """Put back what was there before, if nothing newer replaced it since."""
        async with self.sessions() as s, s.begin():
            r = (await s.execute(text(
                "SELECT upstream_id, previous_json, summary_words, tags_en, tags_ru, "
                "reverted_at FROM catalog_annotation WHERE id = :id FOR UPDATE"),
                {"id": annotation_id})).first()
            if r is None or r.reverted_at is not None:
                return False
            prev = r.previous_json or {}
            if "tool" in prev:
                await s.execute(text(
                    "UPDATE tool_catalog SET tags_en = :en, tags_ru = :ru, tags_source = :src, "
                    "tags_reviewed = false, updated_at = now() WHERE upstream_id = :u "
                    "AND name = :t AND tags_source = 'annotate' AND tags_en = :cur_en "
                    "AND tags_ru = :cur_ru"),
                    {"en": prev.get("tags_en", []), "ru": prev.get("tags_ru", []),
                     "src": prev.get("tags_source") or "offline", "u": r.upstream_id,
                     "t": prev["tool"], "cur_en": list(r.tags_en), "cur_ru": list(r.tags_ru)})
            else:
                await s.execute(text(
                    "UPDATE upstream SET summary_words = :w, summary_source = :src "
                    "WHERE id = :u AND summary_source = 'annotate' AND summary_words = :cur"),
                    {"w": prev.get("summary_words", []), "src": prev.get("summary_source"),
                     "u": r.upstream_id, "cur": list(r.summary_words)})
            await s.execute(text(
                "UPDATE catalog_annotation SET reverted_at = :at, reverted_by = :by "
                "WHERE id = :id"), {"at": self.clock.now(), "by": actor[:80],
                                    "id": annotation_id})
            version = await self._bump(s)
        await self._refresh(version)
        return True

    async def list(self, upstream_id: str | None = None) -> Sequence[Annotation]:
        async with self.sessions() as s:
            rows = (await s.execute(text(
                "SELECT id, upstream_id, summary_words, tags_en, tags_ru, principal_id, "
                "created_at, call_id, reverted_at FROM catalog_annotation "
                "WHERE CAST(:u AS text) IS NULL OR upstream_id = :u "
                "ORDER BY created_at DESC, id LIMIT 500"), {"u": upstream_id})).all()
        return [Annotation(r.id, r.upstream_id, tuple(r.summary_words), tuple(r.tags_en),
                           tuple(r.tags_ru), r.principal_id, r.created_at, r.call_id,
                           r.reverted_at) for r in rows]

    @staticmethod
    async def _bump(s: AsyncSession) -> int:
        return int((await s.execute(text(
            "UPDATE catalog_state SET version = version + 1, changed_at = clock_timestamp() "
            "WHERE id = 1 RETURNING version"))).scalar_one())

    async def _refresh(self, version: int) -> None:
        if self.catalog is None:
            return
        invalidate = getattr(self.catalog, "invalidate", None)
        if invalidate is not None:
            invalidate()
        publish = getattr(self.catalog, "_publish", None)
        if publish is not None:
            await publish(version)


def _error(code: str, message: str) -> ToolResult:
    return ToolResult.text(f"Error ({code}): {message}",
                           structured={"error": code, "message": message}, is_error=True)


class AnnotateProvider:
    """Builtin provider serving ``catalog_annotate`` (scope ``tools``, effect ``write``)."""

    id: str = PROVIDER_ID
    namespace: str = NAMESPACE
    kind: Literal["builtin", "remote", "runner"] = "builtin"

    def __init__(self, annotations: PgAnnotations) -> None:
        self.annotations = annotations

    async def list_tools(self) -> list[ToolDef]:
        return [TOOL]

    def on_tools_changed(self, cb: ToolsChangedCallback) -> None:
        return None  # static tool set

    async def call(self, name: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        if name != TOOL_NAME:
            return _error("unknown_tool", f"unknown catalog tool: {name}")
        if not isinstance(args, dict):
            return _error("invalid_argument", "arguments must be an object")
        try:
            a, what = await self.annotations.annotate(
                args, principal_id=ctx.principal_id, call_id=getattr(ctx, "call_id", None))
        except AnnotateRefused as e:
            return _error(e.code, e.message)
        # core-written reply: ids and counts only, never the submitted words echoed as text
        return ToolResult.text(f"Saved ({what}, annotation {a.id}). The owner can undo it.",
                               structured={"annotation": a.id, "target": what})


__all__ = ["TOOL", "AnnotateProvider", "AnnotateRefused", "PgAnnotations", "check_input"]
