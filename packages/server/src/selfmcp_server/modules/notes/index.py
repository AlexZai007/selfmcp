"""Chunk index for ``notes_search``: Postgres FTS (``note_chunk``) or in-memory for tests.

Both index the same chunks (``chunker.chunk_markdown``) and keep a *marker*
(``<HEAD sha>:<permissions fingerprint>``) so the service can tell when a full
rebuild is needed (startup after external changes, permission edits).
Query semantics: every word must match as a prefix (simple + russian + english
stemming); if nothing matches, any word may match.
"""

from __future__ import annotations

import bisect
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

import snowballstemmer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_server.modules.notes.chunker import chunk_markdown

MARKER_KEY = "notes.index_marker"
MAX_QUERY_WORDS = 12
_WORD = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class IndexDoc:
    path: str
    text: str
    mtime: datetime


@dataclass(frozen=True)
class IndexHit:
    path: str
    chunk_no: int
    heading: str
    text: str
    score: float


def query_words(query: str) -> list[str]:
    words = [w.lower() for w in _WORD.findall(query)]
    return list(dict.fromkeys(words))[:MAX_QUERY_WORDS]


def path_words(path: str) -> str:
    return re.sub(r"[/_.\-]+", " ", path)


class NoteIndex(Protocol):
    async def marker(self) -> str | None: ...
    async def replace_all(self, docs: list[IndexDoc], sha: str, marker: str) -> None: ...
    async def update(self, changes: dict[str, IndexDoc | None], sha: str,
                     marker: str) -> None: ...
    async def search(self, query: str, *, folder: str = "", limit: int = 20) -> list[IndexHit]: ...


# ------------------------------------------------------------------ in-memory

_STEMMERS = (snowballstemmer.stemmer("russian"), snowballstemmer.stemmer("english"))


def _terms(words: list[str]) -> set[str]:
    out = set(words)
    for st in _STEMMERS:
        out.update(st.stemWords(words))
    return out


class MemoryNoteIndex:
    """Same contract as ``PgNoteIndex``; used with fakes and in unit tests.

    Inverted index (term -> chunk keys) plus a sorted term list for prefix lookups.
    """

    def __init__(self) -> None:
        self._chunks: dict[str, list[IndexHit]] = {}
        self._postings: dict[str, set[tuple[str, int]]] = {}
        self._sorted: list[str] | None = None
        self._marker: str | None = None

    async def marker(self) -> str | None:
        return self._marker

    def _add(self, doc: IndexDoc) -> None:
        hits = []
        for c in chunk_markdown(doc.text):
            hits.append(IndexHit(doc.path, c.chunk_no, c.heading, c.text, 0.0))
            words = list({w.lower() for w in
                          _WORD.findall(f"{path_words(doc.path)} {c.heading} {c.text}")})
            for term in _terms(words):
                self._postings.setdefault(term, set()).add((doc.path, c.chunk_no))
        self._chunks[doc.path] = hits
        self._sorted = None

    def _remove(self, path: str) -> None:
        if self._chunks.pop(path, None) is None:
            return
        for term in [t for t, keys in self._postings.items()
                     if any(k[0] == path for k in keys)]:
            keys = {k for k in self._postings[term] if k[0] != path}
            if keys:
                self._postings[term] = keys
            else:
                del self._postings[term]
        self._sorted = None

    async def replace_all(self, docs: list[IndexDoc], sha: str, marker: str) -> None:
        self._chunks, self._postings, self._sorted = {}, {}, None
        for d in docs:
            self._add(d)
        self._marker = marker

    async def update(self, changes: dict[str, IndexDoc | None], sha: str, marker: str) -> None:
        for path, doc in changes.items():
            self._remove(path)
            if doc is not None:
                self._add(doc)
        self._marker = marker

    def _prefix_keys(self, prefix: str) -> set[tuple[str, int]]:
        if self._sorted is None:
            self._sorted = sorted(self._postings)
        terms = self._sorted
        out: set[tuple[str, int]] = set()
        i = bisect.bisect_left(terms, prefix)
        while i < len(terms) and terms[i].startswith(prefix):
            out |= self._postings[terms[i]]
            i += 1
        return out

    async def search(self, query: str, *, folder: str = "", limit: int = 20) -> list[IndexHit]:
        words = query_words(query)
        if not words:
            return []
        prefix = folder + "/" if folder else ""
        matched: dict[tuple[str, int], int] = {}
        for w in words:
            keys: set[tuple[str, int]] = set()
            for q in _terms([w]):
                keys |= self._prefix_keys(q)
            for k in keys:
                if not prefix or k[0].startswith(prefix):
                    matched[k] = matched.get(k, 0) + 1
        for need_all in (True, False):
            keys_ok = [k for k, n in matched.items() if not need_all or n == len(words)]
            if keys_ok:
                keys_ok.sort(key=lambda k: (-matched[k], k[0], k[1]))
                out = []
                for path, no in keys_ok[:limit]:
                    h = self._chunks[path][no]
                    out.append(IndexHit(h.path, h.chunk_no, h.heading, h.text,
                                        matched[(path, no)] / len(words)))
                return out
        return []


# ------------------------------------------------------------------ Postgres

_INSERT = text("""
INSERT INTO note_chunk (path, chunk_no, heading, text, tsv, mtime, sha)
VALUES (:path, :chunk_no, :heading, :body,
        setweight(to_tsvector('simple', :head), 'A')
        || to_tsvector('simple', :body)
        || to_tsvector('russian', :body)
        || to_tsvector('english', :body),
        :mtime, :sha)
""")
_SEARCH = text("""
WITH q AS (
  SELECT to_tsquery('simple', :qs) || to_tsquery('russian', :qs)
         || to_tsquery('english', :qs) AS q)
SELECT c.path, c.chunk_no, c.heading, c.text, ts_rank(c.tsv, q.q) AS score
FROM note_chunk c, q
WHERE c.tsv @@ q.q AND (:prefix = '' OR c.path LIKE :prefix_like ESCAPE '\\')
ORDER BY score DESC, c.path, c.chunk_no
LIMIT :lim
""")


def _like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PgNoteIndex:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def marker(self) -> str | None:
        async with self.engine.connect() as conn:
            row = (await conn.execute(text("SELECT value_json FROM settings WHERE key = :k"),
                                      {"k": MARKER_KEY})).first()
        if row is None:
            return None
        value = row[0]
        if isinstance(value, str):
            value = json.loads(value)
        return str(value.get("marker")) if isinstance(value, dict) else None

    @staticmethod
    def _rows(doc: IndexDoc, sha: str) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for c in chunk_markdown(doc.text):
            rows.append({"path": doc.path, "chunk_no": c.chunk_no, "heading": c.heading,
                         "body": c.text, "head": f"{path_words(doc.path)} {c.heading}",
                         "mtime": doc.mtime, "sha": sha})
        return rows

    async def _set_marker(self, conn: object, marker: str) -> None:
        await conn.execute(  # type: ignore[attr-defined]
            text("INSERT INTO settings (key, value_json, updated_at) "
                 "VALUES (:k, CAST(:v AS jsonb), now()) ON CONFLICT (key) DO UPDATE "
                 "SET value_json = EXCLUDED.value_json, updated_at = now()"),
            {"k": MARKER_KEY, "v": json.dumps({"marker": marker})})

    async def replace_all(self, docs: list[IndexDoc], sha: str, marker: str) -> None:
        rows = [r for d in docs for r in self._rows(d, sha)]
        async with self.engine.begin() as conn:
            await conn.execute(text("DELETE FROM note_chunk"))
            if rows:
                await conn.execute(_INSERT, rows)
            await self._set_marker(conn, marker)

    async def update(self, changes: dict[str, IndexDoc | None], sha: str, marker: str) -> None:
        rows = [r for d in changes.values() if d is not None for r in self._rows(d, sha)]
        async with self.engine.begin() as conn:
            if changes:
                await conn.execute(text("DELETE FROM note_chunk WHERE path = ANY(:paths)"),
                                   {"paths": list(changes)})
            if rows:
                await conn.execute(_INSERT, rows)
            await self._set_marker(conn, marker)

    async def search(self, query: str, *, folder: str = "", limit: int = 20) -> list[IndexHit]:
        words = query_words(query)
        if not words:
            return []
        params = {"prefix": folder, "prefix_like": _like_escape(folder + "/") + "%",
                  "lim": limit}
        async with self.engine.connect() as conn:
            for op in (" & ", " | "):
                qs = op.join(f"{w}:*" for w in words)
                res = await conn.execute(_SEARCH, {**params, "qs": qs})
                hits = [IndexHit(r.path, r.chunk_no, r.heading, r.text, float(r.score))
                        for r in res]
                if hits:
                    return hits
        return []
