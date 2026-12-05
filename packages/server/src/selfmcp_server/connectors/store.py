"""Persistence for connectors, instances, update proposals, audit, rules and events.

``MemoryConnectorStore`` (tests, ``SELFMCP_USE_FAKES``) and ``SqlConnectorStore``
(Postgres, migration 0003). Instances are ``upstream`` rows with ``kind='connector'``.
Sensitive event data is stored only as ciphertext under the server key.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol, cast

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core.contracts.connectors import (
    ConnectorEvent,
    ConnectorRecord,
    InstanceRecord,
    NotificationRule,
    UpdateProposal,
    UpdateStatus,
)
from selfmcp_core.contracts.types import InstanceState, RunMode, SourceKind, Trust
from selfmcp_core.db.models import Upstream
from selfmcp_core.db.models.connectors import (
    Connector,
    ConnectorAudit,
    ConnectorEventRow,
    ConnectorUpdate,
    NotificationRuleRow,
)
from selfmcp_core.scrub import default_scrubber

INSTANCE_FIELDS = frozenset({"state", "last_error", "account_label", "title", "config",
                             "notify_enabled", "notify_previews"})


class Cipher(Protocol):
    """Server-key AEAD (``auth.crypto.ServerKey`` satisfies it)."""

    def encrypt(self, plaintext: bytes, aad: bytes = b"") -> bytes: ...
    def decrypt(self, blob: bytes, aad: bytes = b"") -> bytes: ...


@dataclass(frozen=True)
class AuditRow:
    ts: datetime | None
    connector_id: str | None
    upstream_id: str | None
    actor: str
    action: str
    detail: Mapping[str, Any]


class ConnectorStore(Protocol):
    async def get_connector(self, connector_id: str) -> ConnectorRecord | None: ...
    async def put_connector(self, rec: ConnectorRecord) -> None: ...
    async def connectors(self) -> list[ConnectorRecord]: ...
    async def get_instance(self, instance_id: str) -> InstanceRecord | None: ...
    async def instances(self, *, connector_id: str | None = None) -> list[InstanceRecord]: ...
    async def put_instance(self, rec: InstanceRecord, *, run_mode: RunMode) -> None: ...
    async def update_instance(self, instance_id: str, **fields: Any) -> InstanceRecord: ...
    async def ns_taken(self, ns: str) -> bool: ...
    async def run_mode(self, instance_id: str) -> RunMode | None: ...
    async def add_update(self, prop: UpdateProposal) -> None: ...
    async def get_update(self, update_id: uuid.UUID) -> UpdateProposal | None: ...
    async def updates(self, *, connector_id: str | None = None,
                      status: UpdateStatus | None = None) -> list[UpdateProposal]: ...
    async def set_update_status(self, update_id: uuid.UUID, status: UpdateStatus,
                                decided_by: str | None) -> None: ...
    async def audit(self, *, actor: str, action: str, connector_id: str | None = None,
                    upstream_id: str | None = None,
                    detail: Mapping[str, Any] | None = None) -> None: ...
    async def audit_rows(self, *, upstream_id: str | None = None) -> list[AuditRow]: ...
    async def add_rule(self, rule: NotificationRule) -> None: ...
    async def rules(self, *, upstream_id: str | None = None) -> list[NotificationRule]: ...


class EventStore(Protocol):
    async def insert(self, ev: ConnectorEvent, *, size: int, expires_at: datetime) -> None: ...
    async def stats(self, upstream_id: str) -> tuple[int, int]: ...  # rows, bytes
    async def drop_oldest(self, upstream_id: str, *, max_rows: int, max_bytes: int) -> int: ...
    async def recent(self, *, type: str | None = None, since: datetime | None = None,
                     limit: int = 50, upstream_id: str | None = None,
                     ) -> list[ConnectorEvent]: ...
    async def purge_expired(self, now: datetime) -> int: ...


def _scrubbed_detail(detail: Mapping[str, Any] | None) -> dict[str, Any]:
    return cast(dict[str, Any], default_scrubber.scrub_obj(dict(detail or {})))


# ====================================================================== memory


class MemoryConnectorStore:
    def __init__(self) -> None:
        self.conns: dict[str, ConnectorRecord] = {}
        self.insts: dict[str, InstanceRecord] = {}
        self.modes: dict[str, RunMode] = {}
        self.other_ns: set[str] = set()  # builtins / M1 upstreams sharing the namespace space
        self.ups: dict[uuid.UUID, UpdateProposal] = {}
        self.audits: list[AuditRow] = []
        self.rule_list: list[NotificationRule] = []

    async def get_connector(self, connector_id: str) -> ConnectorRecord | None:
        return self.conns.get(connector_id)

    async def put_connector(self, rec: ConnectorRecord) -> None:
        self.conns[rec.id] = rec
        for iid, inst in list(self.insts.items()):
            if inst.connector_id == rec.id and inst.trust != rec.trust:
                self.insts[iid] = replace(inst, trust=rec.trust)

    async def connectors(self) -> list[ConnectorRecord]:
        return sorted(self.conns.values(), key=lambda c: c.id)

    async def get_instance(self, instance_id: str) -> InstanceRecord | None:
        return self.insts.get(instance_id)

    async def instances(self, *, connector_id: str | None = None) -> list[InstanceRecord]:
        return sorted((i for i in self.insts.values()
                       if connector_id is None or i.connector_id == connector_id),
                      key=lambda i: i.ns)

    async def put_instance(self, rec: InstanceRecord, *, run_mode: RunMode) -> None:
        self.insts[rec.id] = rec
        self.modes[rec.id] = run_mode

    async def update_instance(self, instance_id: str, **fields: Any) -> InstanceRecord:
        bad = set(fields) - INSTANCE_FIELDS
        if bad:
            raise ValueError(f"unknown instance fields {sorted(bad)}")
        inst = replace(self.insts[instance_id], **fields)
        self.insts[instance_id] = inst
        return inst

    async def ns_taken(self, ns: str) -> bool:
        return ns in self.other_ns or any(i.ns == ns for i in self.insts.values())

    async def run_mode(self, instance_id: str) -> RunMode | None:
        return self.modes.get(instance_id)

    async def add_update(self, prop: UpdateProposal) -> None:
        self.ups[prop.id] = prop

    async def get_update(self, update_id: uuid.UUID) -> UpdateProposal | None:
        return self.ups.get(update_id)

    async def updates(self, *, connector_id: str | None = None,
                      status: UpdateStatus | None = None) -> list[UpdateProposal]:
        return [u for u in self.ups.values()
                if (connector_id is None or u.connector_id == connector_id)
                and (status is None or u.status == status)]

    async def set_update_status(self, update_id: uuid.UUID, status: UpdateStatus,
                                decided_by: str | None) -> None:
        self.ups[update_id] = replace(self.ups[update_id], status=status)

    async def audit(self, *, actor: str, action: str, connector_id: str | None = None,
                    upstream_id: str | None = None,
                    detail: Mapping[str, Any] | None = None) -> None:
        self.audits.append(AuditRow(None, connector_id, upstream_id, actor, action,
                                    _scrubbed_detail(detail)))

    async def audit_rows(self, *, upstream_id: str | None = None) -> list[AuditRow]:
        return [a for a in self.audits if upstream_id is None or a.upstream_id == upstream_id]

    async def add_rule(self, rule: NotificationRule) -> None:
        self.rule_list.append(rule)

    async def rules(self, *, upstream_id: str | None = None) -> list[NotificationRule]:
        return [r for r in self.rule_list if upstream_id is None or r.upstream_id == upstream_id]


class MemoryEventStore:
    def __init__(self) -> None:
        self.rows: dict[str, list[tuple[ConnectorEvent, int, datetime]]] = {}

    async def insert(self, ev: ConnectorEvent, *, size: int, expires_at: datetime) -> None:
        self.rows.setdefault(ev.upstream_id, []).append((ev, size, expires_at))

    async def stats(self, upstream_id: str) -> tuple[int, int]:
        rows = self.rows.get(upstream_id, [])
        return len(rows), sum(s for _, s, _ in rows)

    async def drop_oldest(self, upstream_id: str, *, max_rows: int, max_bytes: int) -> int:
        rows = self.rows.get(upstream_id, [])
        rows.sort(key=lambda r: (r[0].ts, r[0].id))
        dropped = 0
        total = sum(s for _, s, _ in rows)
        while rows and (len(rows) > max_rows or total > max_bytes):
            total -= rows.pop(0)[1]
            dropped += 1
        return dropped

    async def recent(self, *, type: str | None = None, since: datetime | None = None,
                     limit: int = 50, upstream_id: str | None = None,
                     ) -> list[ConnectorEvent]:
        evs = [e for uid, rows in self.rows.items() for e, _, _ in rows
               if (upstream_id is None or uid == upstream_id)
               and (type is None or e.type == type) and (since is None or e.ts >= since)]
        evs.sort(key=lambda e: (e.ts, e.id), reverse=True)
        return evs[:limit]

    async def purge_expired(self, now: datetime) -> int:
        n = 0
        for uid, rows in self.rows.items():
            keep = [r for r in rows if r[2] > now]
            n += len(rows) - len(keep)
            self.rows[uid] = keep
        return n


# ====================================================================== Postgres


def _conn_rec(r: Any) -> ConnectorRecord:
    return ConnectorRecord(id=r.id, trust=cast(Trust, r.trust),
                           source_kind=cast(SourceKind, r.source_kind),
                           manifest_hash=r.manifest_hash, artifact_digest=r.artifact_digest,
                           catalog_id=r.catalog_id, manifest_json=dict(r.manifest_json or {}))


class SqlConnectorStore:
    def __init__(self, engine: Callable[[], AsyncEngine]) -> None:
        self._engine = engine

    # ---- connectors
    async def get_connector(self, connector_id: str) -> ConnectorRecord | None:
        async with self._engine().connect() as conn:
            r = (await conn.execute(select(Connector).where(Connector.id == connector_id))
                 ).first()
        return _conn_rec(r) if r is not None else None

    async def put_connector(self, rec: ConnectorRecord) -> None:
        values = {"id": rec.id, "trust": rec.trust, "source_kind": rec.source_kind,
                  "catalog_id": rec.catalog_id, "manifest_json": dict(rec.manifest_json),
                  "manifest_hash": rec.manifest_hash, "artifact_digest": rec.artifact_digest}
        stmt = pg_insert(Connector).values(**values)
        stmt = stmt.on_conflict_do_update(index_elements=[Connector.id], set_={
            **{k: stmt.excluded[k] for k in values if k != "id"}, "updated_at": func.now()})
        async with self._engine().begin() as conn:
            await conn.execute(stmt)

    async def connectors(self) -> list[ConnectorRecord]:
        async with self._engine().connect() as conn:
            rows = (await conn.execute(select(Connector).order_by(Connector.id))).all()
        return [_conn_rec(r) for r in rows]

    # ---- instances
    def _inst_query(self) -> Any:
        return (select(Upstream, Connector.trust)
                .join(Connector, Connector.id == Upstream.connector_id)
                .where(Upstream.kind == "connector"))

    @staticmethod
    def _inst(r: Any) -> InstanceRecord:
        u = r
        return InstanceRecord(id=u.id, connector_id=u.connector_id, ns=u.ns,
                              title=u.title or u.ns, state=cast(InstanceState, u.state),
                              trust=cast(Trust, r.trust), config=dict(u.config_json or {}),
                              notify_enabled=u.notify_enabled,
                              notify_previews=u.notify_previews,
                              account_label=u.account_label, last_error=u.last_error_scrubbed)

    async def get_instance(self, instance_id: str) -> InstanceRecord | None:
        async with self._engine().connect() as conn:
            r = (await conn.execute(self._inst_query().where(Upstream.id == instance_id))
                 ).first()
        return self._inst(r) if r is not None else None

    async def instances(self, *, connector_id: str | None = None) -> list[InstanceRecord]:
        q = self._inst_query().order_by(Upstream.ns)
        if connector_id is not None:
            q = q.where(Upstream.connector_id == connector_id)
        async with self._engine().connect() as conn:
            rows = (await conn.execute(q)).all()
        return [self._inst(r) for r in rows]

    async def put_instance(self, rec: InstanceRecord, *, run_mode: RunMode) -> None:
        values = {"id": rec.id, "ns": rec.ns, "kind": "connector",
                  "connector_id": rec.connector_id, "title": rec.title, "run_mode": run_mode,
                  "config_json": dict(rec.config), "state": rec.state,
                  "notify_enabled": rec.notify_enabled, "notify_previews": rec.notify_previews,
                  "account_label": rec.account_label, "last_error_scrubbed": rec.last_error}
        # an upsert: a removed instance re-added under its own name keeps its row
        # (ADR 0096); ``ns`` is unique, so this never takes another instance's row
        stmt = pg_insert(Upstream).values(**values)
        stmt = stmt.on_conflict_do_update(index_elements=[Upstream.id], set_={
            **{k: stmt.excluded[k] for k in values if k != "id"}, "updated_at": func.now()})
        async with self._engine().begin() as conn:
            await conn.execute(stmt)

    async def update_instance(self, instance_id: str, **fields: Any) -> InstanceRecord:
        bad = set(fields) - INSTANCE_FIELDS
        if bad:
            raise ValueError(f"unknown instance fields {sorted(bad)}")
        cols = {{"last_error": "last_error_scrubbed", "config": "config_json"}.get(k, k):
                (dict(v) if k == "config" else v) for k, v in fields.items()}
        cols["updated_at"] = func.now()
        async with self._engine().begin() as conn:
            await conn.execute(update(Upstream).where(Upstream.id == instance_id).values(**cols))
        got = await self.get_instance(instance_id)
        if got is None:
            raise KeyError(instance_id)
        return got

    async def ns_taken(self, ns: str) -> bool:
        async with self._engine().connect() as conn:
            r = (await conn.execute(select(Upstream.id).where(Upstream.ns == ns))).first()
        return r is not None

    async def run_mode(self, instance_id: str) -> RunMode | None:
        async with self._engine().connect() as conn:
            r = (await conn.execute(select(Upstream.run_mode).where(Upstream.id == instance_id))
                 ).first()
        return cast(RunMode, r[0]) if r is not None and r[0] else None

    # ---- updates
    @staticmethod
    def _upd(r: Any) -> UpdateProposal:
        return UpdateProposal(id=r.id, connector_id=r.connector_id, from_digest=r.from_digest,
                              to_digest=r.to_digest, diff=dict(r.diff_json or {}),
                              status=cast(UpdateStatus, r.status))

    async def add_update(self, prop: UpdateProposal) -> None:
        async with self._engine().begin() as conn:
            await conn.execute(insert(ConnectorUpdate).values(
                id=prop.id, connector_id=prop.connector_id, from_digest=prop.from_digest,
                to_digest=prop.to_digest, diff_json=_scrubbed_detail(prop.diff),
                status=prop.status))

    async def get_update(self, update_id: uuid.UUID) -> UpdateProposal | None:
        async with self._engine().connect() as conn:
            r = (await conn.execute(select(ConnectorUpdate).where(
                ConnectorUpdate.id == update_id))).first()
        return self._upd(r) if r is not None else None

    async def updates(self, *, connector_id: str | None = None,
                      status: UpdateStatus | None = None) -> list[UpdateProposal]:
        q = select(ConnectorUpdate).order_by(ConnectorUpdate.created_at)
        if connector_id is not None:
            q = q.where(ConnectorUpdate.connector_id == connector_id)
        if status is not None:
            q = q.where(ConnectorUpdate.status == status)
        async with self._engine().connect() as conn:
            rows = (await conn.execute(q)).all()
        return [self._upd(r) for r in rows]

    async def set_update_status(self, update_id: uuid.UUID, status: UpdateStatus,
                                decided_by: str | None) -> None:
        async with self._engine().begin() as conn:
            await conn.execute(update(ConnectorUpdate).where(ConnectorUpdate.id == update_id)
                               .values(status=status, decided_by=decided_by,
                                       decided_at=func.now()))

    # ---- audit
    async def audit(self, *, actor: str, action: str, connector_id: str | None = None,
                    upstream_id: str | None = None,
                    detail: Mapping[str, Any] | None = None) -> None:
        async with self._engine().begin() as conn:
            await conn.execute(insert(ConnectorAudit).values(
                connector_id=connector_id, upstream_id=upstream_id, actor=actor, action=action,
                detail_json=_scrubbed_detail(detail)))

    async def audit_rows(self, *, upstream_id: str | None = None) -> list[AuditRow]:
        q = select(ConnectorAudit).order_by(ConnectorAudit.id)
        if upstream_id is not None:
            q = q.where(ConnectorAudit.upstream_id == upstream_id)
        async with self._engine().connect() as conn:
            rows = (await conn.execute(q)).all()
        return [AuditRow(r.ts, r.connector_id, r.upstream_id, r.actor,
                         r.action, dict(r.detail_json or {})) for r in rows]

    # ---- rules
    async def add_rule(self, rule: NotificationRule) -> None:
        async with self._engine().begin() as conn:
            await conn.execute(insert(NotificationRuleRow).values(
                id=rule.id, upstream_id=rule.upstream_id, event_type=rule.event_type,
                filter_json=dict(rule.filter), sinks=list(rule.sinks), enabled=rule.enabled))

    async def rules(self, *, upstream_id: str | None = None) -> list[NotificationRule]:
        q = select(NotificationRuleRow)
        if upstream_id is not None:
            q = q.where(NotificationRuleRow.upstream_id == upstream_id)
        async with self._engine().connect() as conn:
            rows = (await conn.execute(q)).all()
        return [NotificationRule(id=r.id, upstream_id=r.upstream_id,
                                 event_type=r.event_type, filter=dict(r.filter_json),
                                 sinks=tuple(r.sinks), enabled=r.enabled) for r in rows]


class SqlEventStore:
    def __init__(self, engine: Callable[[], AsyncEngine], cipher: Cipher) -> None:
        self._engine = engine
        self._cipher = cipher

    @staticmethod
    def _aad(upstream_id: str, ev_id: str) -> bytes:
        return f"connector_event/{upstream_id}/{ev_id}".encode()

    async def insert(self, ev: ConnectorEvent, *, size: int, expires_at: datetime) -> None:
        blob = json.dumps(dict(ev.data), separators=(",", ":")).encode()
        values: dict[str, Any] = {"id": ev.id, "upstream_id": ev.upstream_id, "type": ev.type,
                                  "ts": ev.ts, "size_bytes": size, "sensitive": ev.sensitive,
                                  "expires_at": expires_at}
        if ev.sensitive:
            values["data_ciphertext"] = self._cipher.encrypt(blob,
                                                             self._aad(ev.upstream_id, ev.id))
        else:
            values["data_json"] = dict(ev.data)
        async with self._engine().begin() as conn:
            await conn.execute(insert(ConnectorEventRow).values(**values))
            await conn.execute(select(func.pg_notify("connector_event", ev.upstream_id)))

    async def stats(self, upstream_id: str) -> tuple[int, int]:
        async with self._engine().connect() as conn:
            r = (await conn.execute(select(func.count(), func.coalesce(
                func.sum(ConnectorEventRow.size_bytes), 0)).where(
                ConnectorEventRow.upstream_id == upstream_id))).one()
        return int(r[0]), int(r[1])

    async def drop_oldest(self, upstream_id: str, *, max_rows: int, max_bytes: int) -> int:
        # Keep the newest rows whose running total fits both caps; delete the rest.
        win = (select(ConnectorEventRow.id,
                      func.row_number().over(order_by=(ConnectorEventRow.ts.desc(),
                                                       ConnectorEventRow.id.desc())).label("rn"),
                      func.sum(ConnectorEventRow.size_bytes).over(
                          order_by=(ConnectorEventRow.ts.desc(), ConnectorEventRow.id.desc()))
                      .label("total"))
               .where(ConnectorEventRow.upstream_id == upstream_id).subquery())
        doomed = select(win.c.id).where((win.c.rn > max_rows) | (win.c.total > max_bytes))
        async with self._engine().begin() as conn:
            res = await conn.execute(delete(ConnectorEventRow).where(
                ConnectorEventRow.id.in_(doomed)))
        return int(res.rowcount or 0)  # type: ignore[attr-defined]

    def _event(self, r: Any) -> ConnectorEvent:
        if r.sensitive and r.data_ciphertext is not None:
            data = json.loads(self._cipher.decrypt(r.data_ciphertext,
                                                   self._aad(r.upstream_id, r.id)))
        else:
            data = dict(r.data_json or {})
        return ConnectorEvent(id=r.id, upstream_id=r.upstream_id, type=r.type, ts=r.ts,
                              data=data, sensitive=r.sensitive)

    async def recent(self, *, type: str | None = None, since: datetime | None = None,
                     limit: int = 50, upstream_id: str | None = None,
                     ) -> list[ConnectorEvent]:
        q = select(ConnectorEventRow).order_by(ConnectorEventRow.ts.desc(),
                                               ConnectorEventRow.id.desc()).limit(limit)
        if type is not None:
            q = q.where(ConnectorEventRow.type == type)
        if since is not None:
            q = q.where(ConnectorEventRow.ts >= since)
        if upstream_id is not None:
            q = q.where(ConnectorEventRow.upstream_id == upstream_id)
        async with self._engine().connect() as conn:
            rows = (await conn.execute(q)).all()
        return [self._event(r) for r in rows]

    async def purge_expired(self, now: datetime) -> int:
        async with self._engine().begin() as conn:
            res = await conn.execute(delete(ConnectorEventRow).where(
                ConnectorEventRow.expires_at <= now))
        return int(res.rowcount or 0)  # type: ignore[attr-defined]


__all__: Sequence[str] = (
    "AuditRow", "Cipher", "ConnectorStore", "EventStore", "MemoryConnectorStore",
    "MemoryEventStore", "SqlConnectorStore", "SqlEventStore",
)
