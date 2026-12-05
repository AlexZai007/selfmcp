"""Persistence for upstream definitions and async jobs (Postgres or in-memory)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.db.models import Job, Upstream
from selfmcp_server.calllog.pgsafe import safe_json, safe_opt


@dataclass
class UpstreamRecord:
    id: str
    ns: str
    kind: str  # remote|builtin
    url: str = ""
    header_refs: dict[str, str] = field(default_factory=dict)
    effects: dict[str, list[str]] = field(default_factory=dict)
    secret_slots: dict[str, list[str]] = field(default_factory=dict)
    long_running: list[str] = field(default_factory=list)
    state: str = "active"
    last_error: str | None = None

    def config(self) -> dict[str, Any]:
        return {"url": self.url, "header_refs": self.header_refs, "effects": self.effects,
                "long_running": self.long_running}


@dataclass
class JobRecord:
    id: str
    call_id: str
    exposed_name: str
    connection_id: uuid.UUID | None
    status: str  # running|ok|error|timeout
    created_at: datetime
    expires_at: datetime
    result: dict[str, Any] | None = None
    error: str | None = None
    finished_at: datetime | None = None
    principal_id: str | None = None  # M7: revoke interrupts a guest's jobs by it (G22)


class GatewayStore(Protocol):
    async def upstreams(self) -> list[UpstreamRecord]: ...
    async def upsert_upstream(self, rec: UpstreamRecord) -> None: ...
    async def set_upstream_state(self, uid: str, state: str, last_error: str | None) -> None: ...
    async def create_job(self, job: JobRecord) -> None: ...
    async def finish_job(self, job_id: str, status: str, *, result: dict[str, Any] | None,
                         error: str | None, finished_at: datetime) -> None:
        """Only a ``running`` job is finished: an ``interrupted`` one (link revoke,
        restart) keeps its status and the late result is dropped."""
        ...
    async def get_job(self, job_id: str) -> JobRecord | None: ...


class MemoryGatewayStore:
    def __init__(self) -> None:
        self.ups: dict[str, UpstreamRecord] = {}
        self.jobs: dict[str, JobRecord] = {}

    async def upstreams(self) -> list[UpstreamRecord]:
        return [replace(u) for u in self.ups.values()]

    async def upsert_upstream(self, rec: UpstreamRecord) -> None:
        self.ups[rec.id] = replace(rec)

    async def set_upstream_state(self, uid: str, state: str, last_error: str | None) -> None:
        if uid in self.ups:
            self.ups[uid].state, self.ups[uid].last_error = state, last_error

    async def create_job(self, job: JobRecord) -> None:
        self.jobs[job.id] = replace(job)

    async def finish_job(self, job_id: str, status: str, *, result: dict[str, Any] | None,
                         error: str | None, finished_at: datetime) -> None:
        j = self.jobs[job_id]
        if j.status != "running":
            return
        j.status, j.result, j.error, j.finished_at = status, result, error, finished_at

    async def get_job(self, job_id: str) -> JobRecord | None:
        j = self.jobs.get(job_id)
        return replace(j) if j else None


class PgGatewayStore:
    def __init__(self, engine: Callable[[], AsyncEngine]) -> None:
        self._engine = engine

    async def upstreams(self) -> list[UpstreamRecord]:
        async with self._engine().connect() as conn:
            rows = (await conn.execute(select(Upstream).order_by(Upstream.ns))).all()
        out = []
        for r in rows:
            cfg = r.config_json or {}
            out.append(UpstreamRecord(
                id=r.id, ns=r.ns, kind=r.kind, url=cfg.get("url", ""),
                header_refs=dict(cfg.get("header_refs", {})),
                effects={k: list(v) for k, v in cfg.get("effects", {}).items()},
                secret_slots={k: list(v) for k, v in (r.secret_slots or {}).items()},
                long_running=list(cfg.get("long_running", [])), state=r.state,
                last_error=r.last_error_scrubbed))
        return out

    async def upsert_upstream(self, rec: UpstreamRecord) -> None:
        values = {"id": rec.id, "ns": rec.ns, "kind": rec.kind, "config_json": rec.config(),
                  "secret_slots": rec.secret_slots, "state": rec.state,
                  "last_error_scrubbed": safe_opt(rec.last_error, 2000)}
        stmt = pg_insert(Upstream).values(**values)
        stmt = stmt.on_conflict_do_update(index_elements=[Upstream.id], set_={
            "ns": stmt.excluded.ns, "kind": stmt.excluded.kind,
            "config_json": stmt.excluded.config_json,
            "secret_slots": stmt.excluded.secret_slots, "updated_at": stmt.excluded.updated_at})
        async with self._engine().begin() as conn:
            await conn.execute(stmt)

    async def set_upstream_state(self, uid: str, state: str, last_error: str | None) -> None:
        async with self._engine().begin() as conn:
            await conn.execute(update(Upstream).where(Upstream.id == uid).values(
                state=state, last_error_scrubbed=safe_opt(last_error, 2000)))

    async def create_job(self, job: JobRecord) -> None:
        async with self._engine().begin() as conn:
            await conn.execute(insert(Job).values(
                id=job.id, call_id=job.call_id, exposed_name=job.exposed_name,
                client_connection_id=job.connection_id, status=job.status,
                created_at=job.created_at, expires_at=job.expires_at,
                principal_id=job.principal_id))

    async def finish_job(self, job_id: str, status: str, *, result: dict[str, Any] | None,
                         error: str | None, finished_at: datetime) -> None:
        async with self._engine().begin() as conn:
            await conn.execute(update(Job).where(Job.id == job_id,
                                                 Job.status == "running").values(
                status=status, result_json=safe_json(result), error_scrubbed=safe_opt(error),
                finished_at=finished_at))

    async def get_job(self, job_id: str) -> JobRecord | None:
        async with self._engine().connect() as conn:
            r = (await conn.execute(select(Job).where(Job.id == job_id))).first()
        if r is None:
            return None
        return JobRecord(id=r.id, call_id=r.call_id, exposed_name=r.exposed_name,
                         connection_id=r.client_connection_id, status=r.status,
                         created_at=r.created_at, expires_at=r.expires_at,
                         result=r.result_json, error=r.error_scrubbed,
                         finished_at=r.finished_at, principal_id=r.principal_id)
