"""``DiskFileStore``: blobs under ``<data>/files/<yyyy>/<id>``, one ``file`` row each
(ARCH §4.12, §16; ADR 0050 #9). The row index is Postgres (``SqlFileIndex``) or in memory
with fakes (``MemoryFileIndex``). ``gc`` removes expired, unsaved files: server data, not
user documents (saved files never expire).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import secrets
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from selfmcp_core import ids
from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.files import (
    FILE_ID_RE,
    FILE_TTL,
    FILES_ROOT,
    MAX_FILE_BYTES,
    SIG_KEY_BYTES,
    URL_TTL,
    Disposition,
    FileNotFound,
    FileRecord,
    FileTooLarge,
    GcReport,
    effective_disposition,
    sign_url,
)

CHUNK = 64 * 1024
GC_BATCH = 500
_MIME = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}$")
_NAME_BAD = re.compile(r"[\\/\x00-\x1f\x7f\"<>|:*?]")


def clean_mime(mime: str) -> str:
    """Bare ``type/subtype`` (parameters dropped); anything odd is octet-stream."""
    base = (mime or "").split(";", 1)[0].strip().lower()
    return base if _MIME.fullmatch(base) else "application/octet-stream"


def clean_name(name: str) -> str:
    """Display name only (never a path): no separators, control or shell characters."""
    out = _NAME_BAD.sub("_", (name or "").strip()).strip(". ")
    return (out or "file")[:200]


def load_or_create_key(path: Path) -> bytes:
    """The URL signing key: 32 random bytes in ``<secrets>/files.key`` (mode 0600)."""
    try:
        key = path.read_bytes()
        if len(key) >= SIG_KEY_BYTES:
            return key
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(SIG_KEY_BYTES)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    try:
        os.link(tmp, path)  # never replace a key another process just wrote
    except FileExistsError:
        key = path.read_bytes()
    except OSError:  # no hard links (some Windows volumes): plain rename
        if not path.exists():
            os.replace(tmp, path)
        key = path.read_bytes()
    finally:
        tmp.unlink(missing_ok=True)
    return key


class FileIndex(Protocol):
    async def insert(self, rec: FileRecord, path: str) -> None: ...
    async def get(self, file_id: str) -> tuple[FileRecord, str] | None: ...
    async def mark_saved(self, file_id: str) -> FileRecord | None: ...
    async def expired(self, now: datetime, limit: int) -> Sequence[tuple[FileRecord, str]]: ...
    async def delete(self, file_ids: Sequence[str]) -> Sequence[str]: ...  # unsaved only
    async def count_saved(self) -> int: ...


class MemoryFileIndex:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[FileRecord, str]] = {}

    async def insert(self, rec: FileRecord, path: str) -> None:
        self.rows[rec.id] = (rec, path)

    async def get(self, file_id: str) -> tuple[FileRecord, str] | None:
        return self.rows.get(file_id)

    async def mark_saved(self, file_id: str) -> FileRecord | None:
        got = self.rows.get(file_id)
        if got is None:
            return None
        rec = replace(got[0], saved=True, expires_at=None)
        self.rows[file_id] = (rec, got[1])
        return rec

    async def expired(self, now: datetime, limit: int) -> Sequence[tuple[FileRecord, str]]:
        return [r for r in self.rows.values() if not r[0].saved
                and r[0].expires_at is not None and r[0].expires_at <= now][:limit]

    async def delete(self, file_ids: Sequence[str]) -> Sequence[str]:
        """Deletes the unsaved rows among ``file_ids``; returns the ids it deleted."""
        gone = [fid for fid in file_ids if fid in self.rows and not self.rows[fid][0].saved]
        for fid in gone:
            del self.rows[fid]
        return gone

    async def count_saved(self) -> int:
        return sum(1 for r, _ in self.rows.values() if r.saved)


class SqlFileIndex:
    """Rows in table ``file`` (migration 0007)."""

    def __init__(self, sessions: Callable[[], Any]) -> None:
        self._sessions = sessions  # () -> async_sessionmaker

    @staticmethod
    def _rec(row: Any) -> tuple[FileRecord, str]:
        return (FileRecord(id=row.id, mime=row.mime, size=row.size, sha256=row.sha256,
                           name=row.name, created_at=row.created_at,
                           expires_at=row.expires_at, saved=row.saved,
                           principal_id=row.principal_id, upstream_id=row.upstream_id,
                           call_id=row.call_id), row.path)

    async def insert(self, rec: FileRecord, path: str) -> None:
        from selfmcp_core.db.models.content import FileRow

        async with self._sessions()() as s, s.begin():
            s.add(FileRow(id=rec.id, mime=rec.mime, size=rec.size, sha256=rec.sha256,
                          name=rec.name, path=path, saved=rec.saved,
                          principal_id=rec.principal_id, upstream_id=rec.upstream_id,
                          call_id=rec.call_id, created_at=rec.created_at,
                          expires_at=rec.expires_at))

    async def get(self, file_id: str) -> tuple[FileRecord, str] | None:
        from selfmcp_core.db.models.content import FileRow

        async with self._sessions()() as s:
            row = await s.get(FileRow, file_id)
            return self._rec(row) if row is not None else None

    async def mark_saved(self, file_id: str) -> FileRecord | None:
        from sqlalchemy import update

        from selfmcp_core.db.models.content import FileRow

        async with self._sessions()() as s, s.begin():
            res = await s.execute(update(FileRow).where(FileRow.id == file_id)
                                  .values(saved=True, expires_at=None).returning(FileRow))
            row = res.scalar_one_or_none()
            return self._rec(row)[0] if row is not None else None

    async def expired(self, now: datetime, limit: int) -> Sequence[tuple[FileRecord, str]]:
        from sqlalchemy import select

        from selfmcp_core.db.models.content import FileRow

        async with self._sessions()() as s:
            res = await s.execute(select(FileRow).where(
                FileRow.saved.is_(False), FileRow.expires_at.is_not(None),
                FileRow.expires_at <= now).order_by(FileRow.expires_at).limit(limit))
            return [self._rec(r) for r in res.scalars().all()]

    async def delete(self, file_ids: Sequence[str]) -> Sequence[str]:
        """Deletes the unsaved rows among ``file_ids``; returns the ids it deleted."""
        from sqlalchemy import delete

        from selfmcp_core.db.models.content import FileRow

        if not file_ids:
            return []
        async with self._sessions()() as s, s.begin():
            res = await s.execute(delete(FileRow).where(
                FileRow.id.in_(list(file_ids)), FileRow.saved.is_(False))
                .returning(FileRow.id))
            return [str(fid) for fid in res.scalars().all()]

    async def count_saved(self) -> int:
        from sqlalchemy import func, select

        from selfmcp_core.db.models.content import FileRow

        async with self._sessions()() as s:
            return int((await s.execute(select(func.count()).select_from(FileRow)
                                        .where(FileRow.saved.is_(True)))).scalar_one())


class DiskFileStore:
    """``contracts.files.FileStore``."""

    def __init__(self, data_dir: Path, key: bytes | Callable[[], bytes], index: FileIndex, *,
                 clock: Clock = system_clock, max_bytes: int = MAX_FILE_BYTES) -> None:
        self.data_dir = data_dir
        self.root = data_dir / FILES_ROOT
        self._key = key
        self.index = index
        self.clock = clock
        self.max_bytes = max_bytes

    @property
    def key(self) -> bytes:
        if callable(self._key):
            self._key = self._key()
        return self._key

    def _full(self, rel: str) -> Path:
        full = (self.data_dir / rel).resolve()
        if not full.is_relative_to(self.root.resolve()):
            raise FileNotFound("path outside the files store")
        return full

    async def put(self, data: bytes | AsyncIterator[bytes], *, mime: str, name: str,
                  principal_id: str = "owner", upstream_id: str | None = None,
                  call_id: str | None = None, ttl: timedelta = FILE_TTL) -> FileRecord:
        now = self.clock.now()
        fid = ids.file_id()
        rel = f"{FILES_ROOT}/{now:%Y}/{fid}"
        full = self.data_dir / rel
        tmp = full.with_name(f".{fid}.part")
        await asyncio.to_thread(full.parent.mkdir, parents=True, exist_ok=True)
        digest = hashlib.sha256()
        size = 0
        fh = await asyncio.to_thread(open, tmp, "xb")
        try:
            chunks: AsyncIterator[bytes] = _one(data) if isinstance(data, bytes) else data
            async for chunk in chunks:
                size += len(chunk)
                if size > self.max_bytes:
                    raise FileTooLarge(clean_name(name))
                digest.update(chunk)
                await asyncio.to_thread(fh.write, chunk)
            await asyncio.to_thread(fh.flush)
            await asyncio.to_thread(os.fsync, fh.fileno())
            fh.close()
            await asyncio.to_thread(os.replace, tmp, full)
        except BaseException:
            fh.close()
            tmp.unlink(missing_ok=True)
            raise
        rec = FileRecord(id=fid, mime=clean_mime(mime), size=size, sha256=digest.hexdigest(),
                         name=clean_name(name), created_at=now, expires_at=now + ttl,
                         principal_id=principal_id, upstream_id=upstream_id, call_id=call_id)
        try:
            await self.index.insert(rec, rel)
        except BaseException:
            full.unlink(missing_ok=True)
            raise
        return rec

    async def get(self, file_id: str) -> FileRecord | None:
        if not FILE_ID_RE.fullmatch(file_id or ""):
            return None
        got = await self.index.get(file_id)
        return got[0] if got is not None else None

    async def open(self, file_id: str) -> AsyncIterator[bytes]:
        got = await self.index.get(file_id) if FILE_ID_RE.fullmatch(file_id or "") else None
        if got is None:
            raise FileNotFound(file_id)
        full = self._full(got[1])
        try:
            fh = await asyncio.to_thread(open, full, "rb")
        except FileNotFoundError as exc:
            raise FileNotFound(file_id) from exc
        try:
            while chunk := await asyncio.to_thread(fh.read, CHUNK):
                yield chunk
        finally:
            fh.close()

    async def save(self, file_id: str) -> FileRecord:
        rec = await self.index.mark_saved(file_id) if FILE_ID_RE.fullmatch(file_id or "") \
            else None
        if rec is None:
            raise FileNotFound(file_id)
        return rec

    async def signed_url(self, file_id: str, *, ttl: timedelta = URL_TTL,
                         disposition: Disposition = "inline") -> str:
        rec = await self.get(file_id)
        if rec is None:
            raise FileNotFound(file_id)
        return sign_url(self.key, file_id, now=self.clock.now(), ttl=ttl,
                        disposition=effective_disposition(rec.mime, disposition))

    async def gc(self, now: datetime) -> GcReport:
        removed = freed = 0
        while True:
            batch = await self.index.expired(now, GC_BATCH)
            if not batch:
                break
            # rows first, and only rows still unsaved: a file the owner saves between
            # expired() and here keeps its row and its blob. A blob left behind by a
            # failed unlink is never served without its row.
            gone = set(await self.index.delete([rec.id for rec, _ in batch]))
            for rec, rel in batch:
                if rec.id not in gone:
                    continue
                with contextlib.suppress(OSError, FileNotFound):
                    await asyncio.to_thread(self._full(rel).unlink, missing_ok=True)
                freed += rec.size
                removed += 1
            if len(batch) < GC_BATCH:
                break
        return GcReport(removed, freed, await self.index.count_saved())

    async def result_ref(self, rec: FileRecord, base_url: str, *,
                         preview: str = "") -> dict[str, Any]:
        """``{url, mime, size, preview}`` the model gets instead of a large result."""
        url = await self.signed_url(rec.id)
        return {"url": base_url.rstrip("/") + url, "mime": rec.mime, "size": rec.size,
                "name": rec.name, "preview": preview}


async def _one(data: bytes) -> AsyncIterator[bytes]:
    for i in range(0, len(data), CHUNK):
        yield data[i:i + CHUNK]
