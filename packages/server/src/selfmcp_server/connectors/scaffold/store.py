"""Scaffold rows: projects, test runs (the 10/h quota survives restarts), approved OCI
registries. ``PgScaffoldStore`` over migration 0007 tables; ``MemoryScaffoldStore`` for
fakes/tests (ADR 0050 #13, ADR 0057)."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from selfmcp_core.db.models import OciRegistryAllow, ScaffoldProjectRow, ScaffoldTestRunRow


@dataclass(frozen=True)
class ProjectRec:
    name: str
    language: str
    purpose: str
    principal_id: str
    connection_id: uuid.UUID | None
    head_sha: str | None
    approved_sha: str | None
    connector_id: str | None
    created_at: datetime


class ScaffoldStore(Protocol):
    async def get(self, name: str) -> ProjectRec | None: ...
    async def add(self, rec: ProjectRec) -> bool: ...  # False when the name exists
    async def set_head(self, name: str, sha: str) -> None: ...
    async def set_approved(self, name: str, sha: str, connector_id: str) -> None: ...
    async def all(self) -> list[ProjectRec]: ...
    async def runs_since(self, connection_id: uuid.UUID | None, since: datetime) -> int: ...
    async def start_run(self, name: str, connection_id: uuid.UUID | None,
                        at: datetime) -> int: ...
    async def finish_run(self, run_id: int, status: str, duration_ms: int) -> None: ...
    # the quota check and the run start as one step across processes (ADR 0057 #2):
    # (run id, runs counted before it) or (None, runs counted) when the quota is used up
    async def start_run_within(self, name: str, connection_id: uuid.UUID | None,
                               at: datetime, since: datetime,
                               limit: int) -> tuple[int | None, int]: ...
    async def registries(self) -> list[str]: ...
    async def allow_registry(self, host: str, approval_id: str | None, at: datetime) -> None: ...
    async def revoke_registry(self, host: str) -> bool: ...


class MemoryScaffoldStore:
    def __init__(self) -> None:
        self.projects: dict[str, ProjectRec] = {}
        self.runs: list[tuple[int, str, uuid.UUID | None, datetime, str]] = []
        self.allowed: dict[str, str | None] = {}

    async def get(self, name: str) -> ProjectRec | None:
        return self.projects.get(name)

    async def add(self, rec: ProjectRec) -> bool:
        if rec.name in self.projects:
            return False
        self.projects[rec.name] = rec
        return True

    async def set_head(self, name: str, sha: str) -> None:
        self.projects[name] = replace(self.projects[name], head_sha=sha)

    async def set_approved(self, name: str, sha: str, connector_id: str) -> None:
        self.projects[name] = replace(self.projects[name], approved_sha=sha,
                                      connector_id=connector_id)

    async def all(self) -> list[ProjectRec]:
        return sorted(self.projects.values(), key=lambda r: r.name)

    async def runs_since(self, connection_id: uuid.UUID | None, since: datetime) -> int:
        return sum(1 for _, _, c, t, _ in self.runs if c == connection_id and t > since)

    async def start_run(self, name: str, connection_id: uuid.UUID | None,
                        at: datetime) -> int:
        rid = len(self.runs) + 1
        self.runs.append((rid, name, connection_id, at, "running"))
        return rid

    async def start_run_within(self, name: str, connection_id: uuid.UUID | None,
                               at: datetime, since: datetime,
                               limit: int) -> tuple[int | None, int]:
        used = await self.runs_since(connection_id, since)
        if used >= limit:
            return None, used
        return await self.start_run(name, connection_id, at), used

    async def finish_run(self, run_id: int, status: str, duration_ms: int) -> None:
        i = run_id - 1
        rid, name, c, t, _ = self.runs[i]
        self.runs[i] = (rid, name, c, t, status)

    async def registries(self) -> list[str]:
        return sorted(self.allowed)

    async def allow_registry(self, host: str, approval_id: str | None, at: datetime) -> None:
        self.allowed[host] = approval_id

    async def revoke_registry(self, host: str) -> bool:
        return self.allowed.pop(host, "missing") != "missing"


def _rec(r: ScaffoldProjectRow) -> ProjectRec:
    return ProjectRec(r.name, r.language, r.purpose, r.principal_id, r.connection_id,
                      r.head_sha, r.approved_sha, r.connector_id, r.created_at)


class PgScaffoldStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def get(self, name: str) -> ProjectRec | None:
        async with self.sessions() as s:
            r = await s.get(ScaffoldProjectRow, name)
            return _rec(r) if r else None

    async def add(self, rec: ProjectRec) -> bool:
        async with self.sessions() as s, s.begin():
            res = await s.execute(insert(ScaffoldProjectRow).values(
                name=rec.name, language=rec.language, purpose=rec.purpose,
                principal_id=rec.principal_id, connection_id=rec.connection_id,
                head_sha=rec.head_sha, created_at=rec.created_at, updated_at=rec.created_at,
            ).on_conflict_do_nothing(index_elements=["name"]))
            return bool(res.rowcount)  # type: ignore[attr-defined]

    async def set_head(self, name: str, sha: str) -> None:
        async with self.sessions() as s, s.begin():
            await s.execute(update(ScaffoldProjectRow).where(ScaffoldProjectRow.name == name)
                            .values(head_sha=sha, updated_at=func.now()))

    async def set_approved(self, name: str, sha: str, connector_id: str) -> None:
        async with self.sessions() as s, s.begin():
            await s.execute(update(ScaffoldProjectRow).where(ScaffoldProjectRow.name == name)
                            .values(approved_sha=sha, connector_id=connector_id,
                                    updated_at=func.now()))

    async def all(self) -> list[ProjectRec]:
        async with self.sessions() as s:
            rows = (await s.execute(select(ScaffoldProjectRow)
                                    .order_by(ScaffoldProjectRow.name))).scalars().all()
            return [_rec(r) for r in rows]

    async def runs_since(self, connection_id: uuid.UUID | None, since: datetime) -> int:
        cond = (ScaffoldTestRunRow.connection_id.is_(None) if connection_id is None
                else ScaffoldTestRunRow.connection_id == connection_id)
        async with self.sessions() as s:
            n = await s.scalar(select(func.count()).select_from(ScaffoldTestRunRow)
                               .where(cond, ScaffoldTestRunRow.started_at > since))
            return int(n or 0)

    async def start_run(self, name: str, connection_id: uuid.UUID | None,
                        at: datetime) -> int:
        async with self.sessions() as s, s.begin():
            row = ScaffoldTestRunRow(name=name, connection_id=connection_id, started_at=at)
            s.add(row)
            await s.flush()
            return int(row.id)

    async def start_run_within(self, name: str, connection_id: uuid.UUID | None,
                               at: datetime, since: datetime,
                               limit: int) -> tuple[int | None, int]:
        cond = (ScaffoldTestRunRow.connection_id.is_(None) if connection_id is None
                else ScaffoldTestRunRow.connection_id == connection_id)
        key = int.from_bytes(hashlib.sha256(
            f"scaffold-test:{connection_id}".encode()).digest()[:8], "big", signed=True)
        async with self.sessions() as s, s.begin():
            # serialises the count + insert of one connection across app and worker
            await s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
            used = int(await s.scalar(select(func.count()).select_from(ScaffoldTestRunRow)
                                      .where(cond, ScaffoldTestRunRow.started_at > since))
                       or 0)
            if used >= limit:
                return None, used
            row = ScaffoldTestRunRow(name=name, connection_id=connection_id, started_at=at)
            s.add(row)
            await s.flush()
            return int(row.id), used

    async def finish_run(self, run_id: int, status: str, duration_ms: int) -> None:
        async with self.sessions() as s, s.begin():
            await s.execute(update(ScaffoldTestRunRow).where(ScaffoldTestRunRow.id == run_id)
                            .values(status=status, duration_ms=duration_ms))

    async def registries(self) -> list[str]:
        async with self.sessions() as s:
            return list((await s.execute(select(OciRegistryAllow.host)
                                         .order_by(OciRegistryAllow.host))).scalars())

    async def allow_registry(self, host: str, approval_id: str | None, at: datetime) -> None:
        async with self.sessions() as s, s.begin():
            await s.execute(insert(OciRegistryAllow).values(
                host=host, approval_id=approval_id, approved_at=at).on_conflict_do_update(
                index_elements=["host"], set_={"approval_id": approval_id, "approved_at": at}))

    async def revoke_registry(self, host: str) -> bool:
        async with self.sessions() as s, s.begin():
            res = await s.execute(delete(OciRegistryAllow).where(OciRegistryAllow.host == host))
            return bool(res.rowcount)  # type: ignore[attr-defined]
