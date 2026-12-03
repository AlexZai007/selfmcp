"""Official MCP Registry snapshot import (PLAN M4; ARCH §4.14 #1; ADR 0020 #12, ADR 0050 #3,
ADR 0052).

A worker job pages the registry (``GET /v0/servers``) and stores every ``server.json`` as
data in ``registry_snapshot``/``registry_entry``: trust ``community``, unreviewed, never
instructions. Offline inference (``InferCatalog.snapshot``) reads ``docs()`` of the newest
``complete`` snapshot, so a failed or partial run never replaces a good one.

Sources: ``OfflineRegistrySource`` (a vendored snapshot file: tests, air-gapped installs)
and ``HttpRegistrySource`` (the registry through the app's egress helper; owner-enabled,
``SELFMCP_REGISTRY_URL``). Neither is ever called from a model-channel request.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core import ids
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.curated import (
    REGISTRY_META_KEY,
    SNAPSHOT_MAX_DOC_BYTES,
    SNAPSHOT_MAX_ENTRIES,
    RegistryEntry,
    RegistryPage,
    RegistrySnapshot,
    RegistrySnapshots,
    RegistrySource,
    SnapshotState,
)
from selfmcp_core.contracts.inbox import Inbox, InboxItem

log = logging.getLogger(__name__)

PAGE_LIMIT = 100
KEEP_COMPLETE = 3  # older complete snapshots are pruned (server data, not user data)
STALE_AFTER = timedelta(days=7)
_STATUSES = ("active", "deprecated", "deleted")


class RegistrySettings(BaseSettings):
    """``SELFMCP_REGISTRY_*``. Off by default: the owner turns the periodic import on."""

    model_config = SettingsConfigDict(env_prefix="SELFMCP_REGISTRY_", extra="ignore",
                                      frozen=True)

    enabled: bool = False
    url: str | None = None  # https base of the registry API; None = offline file only
    snapshot_path: Path | None = None  # vendored snapshot file (offline source)
    interval_h: int = 24
    page_limit: int = PAGE_LIMIT


class RegistryImportError(RuntimeError):
    """Code-like reason; stored scrubbed on the snapshot row."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# ------------------------------------------------------------------ page parsing


def _dt(v: Any) -> datetime | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_entry(item: Any) -> RegistryEntry | None:
    """One ``servers[]`` item (``{"server": {...}, "_meta": {...}}``, or a bare
    ``server.json`` from older API versions). None = unusable (skipped, counted)."""
    if not isinstance(item, Mapping):
        return None
    server = item.get("server")
    doc: Mapping[str, Any] = server if isinstance(server, Mapping) else item
    meta_src = item.get("_meta") if isinstance(item.get("_meta"), Mapping) else (
        doc.get("_meta") if isinstance(doc.get("_meta"), Mapping) else {})
    meta = meta_src.get(REGISTRY_META_KEY) if isinstance(meta_src, Mapping) else None
    meta = meta if isinstance(meta, Mapping) else {}
    name, version = doc.get("name"), doc.get("version")
    if not isinstance(name, str) or "/" not in name or len(name) > 200:
        return None
    if not isinstance(version, str) or not version or len(version) > 64:
        return None
    try:
        raw = json.dumps(doc, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return None
    if len(raw.encode()) > SNAPSHOT_MAX_DOC_BYTES:
        return None
    status = meta.get("status", "active")
    return RegistryEntry(
        registry_name=name, version=version, server_json=json.loads(raw),
        status=status if status in _STATUSES else "active",
        is_latest=bool(meta.get("isLatest", meta.get("is_latest", True))),
        published_at=_dt(meta.get("publishedAt")), updated_at=_dt(meta.get("updatedAt")))


def parse_page(body: Any) -> tuple[list[RegistryEntry], int, str | None]:
    """(entries, skipped, next cursor) of one ``/v0/servers`` response body."""
    if not isinstance(body, Mapping) or not isinstance(body.get("servers"), list):
        raise RegistryImportError("bad_page")
    out: list[RegistryEntry] = []
    skipped = 0
    for item in body["servers"]:
        e = parse_entry(item)
        if e is None:
            skipped += 1
        else:
            out.append(e)
    raw_md = body.get("metadata")
    md: Mapping[str, Any] = raw_md if isinstance(raw_md, Mapping) else {}
    cursor = md.get("nextCursor") or md.get("next_cursor")
    return out, skipped, cursor if isinstance(cursor, str) and cursor else None


def identifiers(doc: Mapping[str, Any]) -> list[str]:
    """``npm:<pkg>``, ``pypi:<pkg>``, ``oci:<image>``, ``remote:<url>`` for lookups by what
    a user pastes (offline inference)."""
    out: list[str] = []
    for p in doc.get("packages") or ():
        if isinstance(p, Mapping) and isinstance(p.get("identifier"), str):
            kind = str(p.get("registryType") or p.get("registry_type") or "").lower()
            if kind in ("npm", "pypi", "oci"):
                ident = p["identifier"].lower() if kind == "pypi" else p["identifier"]
                out.append(f"{kind}:{ident}")
    for r in doc.get("remotes") or ():
        if isinstance(r, Mapping) and isinstance(r.get("url"), str):
            out.append(f"remote:{r['url']}")
    return sorted(set(out))[:32]


# ------------------------------------------------------------------ sources


class OfflineRegistrySource:
    """Pages from a vendored snapshot file: ``{"pages": [<page body>, ...]}`` or one page
    body. The cursor is the page index."""

    def __init__(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        self.pages: list[Any] = data["pages"] if isinstance(data, Mapping) and "pages" in data \
            else [data]
        self.skipped = 0

    async def page(self, cursor: str | None, limit: int) -> RegistryPage:
        idx = int(cursor or 0)
        if not 0 <= idx < len(self.pages):
            return RegistryPage(())
        entries, skipped, _ = parse_page(self.pages[idx])
        self.skipped += skipped
        nxt = str(idx + 1) if idx + 1 < len(self.pages) else None
        return RegistryPage(entries, nxt)


class HttpRegistrySource:
    """The live registry. ``client`` is built by the app with the egress helper as proxy
    (the worker has no direct internet); tests pass an ``httpx.MockTransport`` client."""

    def __init__(self, base_url: str, client: Any) -> None:
        if not base_url.startswith("https://"):
            raise ValueError("registry url must be https")
        self.base = base_url.rstrip("/")
        self.client = client
        self.skipped = 0

    async def page(self, cursor: str | None, limit: int) -> RegistryPage:
        params: dict[str, Any] = {"limit": max(1, min(limit, PAGE_LIMIT))}
        if cursor:
            params["cursor"] = cursor
        try:
            r = await self.client.get(f"{self.base}/v0/servers", params=params, timeout=30.0,
                                      follow_redirects=False)
        except Exception as e:
            raise RegistryImportError("unreachable") from e
        if r.status_code != 200:
            raise RegistryImportError(f"http_{r.status_code}")
        if len(r.content) > 8 * 1024 * 1024:
            raise RegistryImportError("page_too_large")
        try:
            body = r.json()
        except ValueError as e:
            raise RegistryImportError("bad_json") from e
        entries, skipped, nxt = parse_page(body)
        self.skipped += skipped
        return RegistryPage(entries, nxt)


# ------------------------------------------------------------------ Postgres store


def _doc_sha(doc: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=False)
                          .encode()).hexdigest()


class PgRegistrySnapshots:
    """``RegistrySnapshots`` over ``registry_snapshot``/``registry_entry``."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession] | Any,
                 clock: Clock = system_clock) -> None:
        self._src = sessions
        self.clock = clock

    @property
    def sessions(self) -> async_sessionmaker[AsyncSession]:
        src = self._src
        return src if isinstance(src, async_sessionmaker) else src()  # type: ignore[no-any-return]

    async def begin(self) -> RegistrySnapshot:
        s = RegistrySnapshot(ids.registry_snapshot_id(), self.clock.now(), "running")
        async with self.sessions() as ss, ss.begin():
            await ss.execute(text("INSERT INTO registry_snapshot (id, started_at, state) "
                                  "VALUES (:id, :at, 'running')"), {"id": s.id, "at": s.started_at})
        return s

    async def add(self, snapshot_id: str, entries: Sequence[RegistryEntry]) -> int:
        if not entries:
            return 0
        async with self.sessions() as ss, ss.begin():
            state = (await ss.execute(text("SELECT state FROM registry_snapshot WHERE id = :id "
                                           "FOR UPDATE"), {"id": snapshot_id})).scalar()
            if state != "running":
                raise ValueError("snapshot is closed")
            rows = [{"s": snapshot_id, "n": e.registry_name, "v": e.version, "st": e.status,
                     "l": e.is_latest, "p": e.published_at, "u": e.updated_at,
                     "i": identifiers(e.server_json), "h": _doc_sha(e.server_json),
                     "d": json.dumps(e.server_json, ensure_ascii=False)} for e in entries]
            res = await ss.execute(text(
                "INSERT INTO registry_entry (snapshot_id, registry_name, version, status, "
                "is_latest, published_at, updated_at, identifiers, doc_sha256, server_json) "
                "VALUES (:s, :n, :v, :st, :l, :p, :u, :i, :h, CAST(:d AS jsonb)) "
                "ON CONFLICT DO NOTHING"), rows)
            return int(res.rowcount or 0)  # type: ignore[attr-defined]

    async def finish(self, snapshot_id: str, *, state: SnapshotState,
                     error: str | None = None, skipped: int = 0) -> RegistrySnapshot:
        async with self.sessions() as ss, ss.begin():
            rows = (await ss.execute(text(
                "SELECT registry_name, version, doc_sha256 FROM registry_entry "
                "WHERE snapshot_id = :id"), {"id": snapshot_id})).all()
            digest = hashlib.sha256("\n".join(sorted(
                f"{r.registry_name}\0{r.version}\0{r.doc_sha256}" for r in rows)).encode()
            ).hexdigest()
            r = (await ss.execute(text(
                "UPDATE registry_snapshot SET state = :st, finished_at = :at, entry_count = :n, "
                "skipped = :sk, sha256 = :h, error = :err WHERE id = :id "
                "RETURNING id, started_at, finished_at, state, entry_count, skipped, sha256, "
                "error"), {"st": state, "at": self.clock.now(), "n": len(rows), "sk": skipped,
                           "h": digest, "err": (error or None) and error[:120],
                           "id": snapshot_id})).one()
            if state == "complete":
                # keep the newest few complete snapshots (+ anything running); entries
                # cascade. This is the server's cache of public data, not user data.
                await ss.execute(text(
                    "DELETE FROM registry_snapshot WHERE id IN (SELECT id FROM registry_snapshot "
                    "WHERE state <> 'running' AND id NOT IN (SELECT id FROM registry_snapshot "
                    "WHERE state = 'complete' ORDER BY finished_at DESC, id DESC LIMIT :k))"),
                    {"k": KEEP_COMPLETE})
        return _snap(r)

    async def current(self) -> RegistrySnapshot | None:
        async with self.sessions() as ss:
            r = (await ss.execute(text(
                "SELECT id, started_at, finished_at, state, entry_count, skipped, sha256, error "
                "FROM registry_snapshot WHERE state = 'complete' "
                "ORDER BY finished_at DESC, id DESC LIMIT 1"))).first()
        return _snap(r) if r is not None else None

    async def docs(self) -> Sequence[Mapping[str, Any]]:
        cur = await self.current()
        if cur is None:
            return []
        async with self.sessions() as ss:
            rows = (await ss.execute(text(
                "SELECT DISTINCT ON (registry_name) server_json FROM registry_entry "
                "WHERE snapshot_id = :id AND status = 'active' AND is_latest "
                "ORDER BY registry_name, updated_at DESC NULLS LAST, version DESC"),
                {"id": cur.id})).scalars().all()
        return [dict(r) for r in rows]

    async def lookup(self, registry_name: str) -> RegistryEntry | None:
        cur = await self.current()
        if cur is None:
            return None
        async with self.sessions() as ss:
            r = (await ss.execute(text(
                "SELECT registry_name, version, server_json, status, is_latest, published_at, "
                "updated_at FROM registry_entry WHERE snapshot_id = :id AND registry_name = :n "
                "ORDER BY is_latest DESC, updated_at DESC NULLS LAST LIMIT 1"),
                {"id": cur.id, "n": registry_name})).first()
        return _entry(r) if r is not None else None

    async def by_identifier(self, ident: str) -> list[RegistryEntry]:
        """Entries of the current snapshot that publish ``npm:<pkg>`` etc. (GIN index)."""
        cur = await self.current()
        if cur is None:
            return []
        async with self.sessions() as ss:
            rows = (await ss.execute(text(
                "SELECT registry_name, version, server_json, status, is_latest, published_at, "
                "updated_at FROM registry_entry WHERE snapshot_id = :id "
                "AND identifiers @> ARRAY[:i]::text[] AND is_latest ORDER BY registry_name"),
                {"id": cur.id, "i": ident})).all()
        return [_entry(r) for r in rows]


def _snap(r: Any) -> RegistrySnapshot:
    return RegistrySnapshot(r.id, r.started_at, r.state, r.finished_at, int(r.entry_count or 0),
                            int(r.skipped or 0), r.sha256 or "", r.error)


def _entry(r: Any) -> RegistryEntry:
    doc = r.server_json if isinstance(r.server_json, Mapping) else json.loads(r.server_json)
    return RegistryEntry(r.registry_name, r.version, doc, r.status, bool(r.is_latest),
                         r.published_at, r.updated_at)


# ------------------------------------------------------------------ the job


async def import_snapshot(source: RegistrySource, store: RegistrySnapshots, *,
                          inbox: Inbox | None = None, page_limit: int = PAGE_LIMIT,
                          max_entries: int = SNAPSHOT_MAX_ENTRIES,
                          clock: Clock = system_clock) -> RegistrySnapshot:
    """Page ``source`` into a new snapshot. Never raises for a registry problem: the
    snapshot ends ``failed`` with a code, the previous ``complete`` one stays current and
    the owner gets one Inbox notice (deduped while pending)."""
    snap = await store.begin()
    seen_cursors: set[str] = set()
    cursor: str | None = None
    total = 0
    try:
        while True:
            page = await source.page(cursor, page_limit)
            total += len(page.entries)
            if total > max_entries:
                raise RegistryImportError("too_many_entries")
            await store.add(snap.id, list(page.entries))
            cursor = page.next_cursor
            if cursor is None:
                break
            if cursor in seen_cursors or len(seen_cursors) > max_entries:
                raise RegistryImportError("cursor_loop")
            seen_cursors.add(cursor)
    except Exception as e:
        code = e.code if isinstance(e, RegistryImportError) else "import_error"
        log.warning("registry snapshot failed", extra={"fields": {"code": code}})
        done = await _finish(store, snap.id, "failed", code, getattr(source, "skipped", 0))
        await _notice(inbox, clock, code, done)
        return done
    return await _finish(store, snap.id, "complete", None, getattr(source, "skipped", 0))


async def _finish(store: RegistrySnapshots, sid: str, state: SnapshotState, error: str | None,
                  skipped: int) -> RegistrySnapshot:
    if isinstance(store, PgRegistrySnapshots):
        return await store.finish(sid, state=state, error=error, skipped=skipped)
    done = await store.finish(sid, state=state, error=error)
    return replace(done, skipped=skipped) if skipped else done


async def _notice(inbox: Inbox | None, clock: Clock, code: str,
                  snap: RegistrySnapshot) -> None:
    if inbox is None:
        return
    now = clock.now()
    await inbox.add(InboxItem(
        id=ids.inbox_notice_id(), kind="notice", topic="registry.snapshot", status="pending",
        created_at=now, expires_at=now + timedelta(days=14),
        body={"code": code, "snapshot": snap.id}, dedupe_key="registry.snapshot"))


async def stale(store: RegistrySnapshots, clock: Clock = system_clock) -> bool:
    """True when there is no complete snapshot or the newest is older than a week."""
    cur = await store.current()
    return cur is None or (cur.finished_at or cur.started_at) < clock.now() - STALE_AFTER


def build_source(settings: RegistrySettings, client: Any | None = None) -> RegistrySource | None:
    if settings.url and client is not None:
        return HttpRegistrySource(settings.url, client)
    if settings.snapshot_path is not None:
        return OfflineRegistrySource(settings.snapshot_path)
    return None


__all__ = ["HttpRegistrySource", "OfflineRegistrySource", "PgRegistrySnapshots",
           "RegistryImportError", "RegistrySettings", "build_source", "identifiers",
           "import_snapshot", "parse_entry", "parse_page", "stale"]
