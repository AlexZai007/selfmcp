"""Adapters from what the app already has (auth service, call log, catalog files) to the
panel's ports. Nothing here owns state."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from selfmcp_server.panel.deps import ActivityRow, ActivityStats, CatalogItem, ConnectionView

OK_STATUSES = ("ok", "pending_confirmation", "running")


def owner_totp_secret(svc: Any) -> Any:
    """The owner's sign-in authenticator secret (server-key encrypted in ``auth``), for the
    Security screen's one-time copy into vaultd (ADR 0095). Never rendered or logged."""

    async def get() -> str | None:
        owner = await svc.store.get_owner()
        return svc.owner.totp_secret(owner) if owner is not None else None

    return get


class AuthOwnerLogin:
    """Owner password + TOTP through the auth service (same limits as the consent page)."""

    def __init__(self, svc: Any) -> None:
        self.svc = svc

    def throttled(self, ip: str) -> float:
        lim = self.svc.limits
        wait = max(lim.lockout.retry_after(ip), lim.login.retry_after(ip))
        if wait > 0:
            return float(wait)
        return 0.0 if lim.login.hit(ip) else 1.0

    async def verify(self, password: str, totp: str, *, ip: str) -> uuid.UUID | None:
        lim = self.svc.limits
        owner = await self.svc.store.get_owner()
        async with lim.login_slots:
            pw_ok = await self.svc.owner.verify_password(owner, password)
        ok = bool(pw_ok and owner is not None
                  and await self.svc.owner.verify_totp(owner, totp))
        if ok:
            lim.lockout.success(ip)
        else:
            lim.lockout.failure(ip)
        await self.svc.store.log_event("login", ok=ok, ip=ip, detail="panel")
        return owner.id if ok and owner is not None else None


class AuthConnections:
    def __init__(self, svc: Any) -> None:
        self.svc = svc

    async def list(self) -> Sequence[ConnectionView]:
        return [ConnectionView(
            id=c.id, label=c.label, family=c.family, mode=c.mode_override or c.mode,
            scopes=tuple(c.scopes), created_at=c.created_at, device_id=c.device_id,
            upstream_allow=tuple(c.upstream_allow) if c.upstream_allow is not None else None,
            last_used_at=c.last_used_at, last_ip=c.last_ip, revoked_at=c.revoked_at)
            for c in await self.svc.store.list_connections()]

    async def revoke(self, connection_id: uuid.UUID) -> bool:
        return bool(await self.svc.revoke_connection(connection_id))


class MemoryActivity:
    """Over a call log that keeps ``records`` in memory (fakes, tests)."""

    def __init__(self, calllog: Any) -> None:
        self.calllog = calllog

    def _rows(self) -> list[Any]:
        return [r for r in getattr(self.calllog, "records", []) if r.eval_run_id is None]

    async def recent(self, *, limit: int = 50,
                     before: datetime | None = None) -> Sequence[ActivityRow]:
        rows = sorted((r for r in self._rows() if before is None or r.ts < before),
                      key=lambda r: r.ts, reverse=True)[:limit]
        return [ActivityRow(
            ts=r.ts, tool=r.tool, status=r.status, client_family=r.client_family,
            upstream=r.upstream, connection_id=r.client_connection_id, device_id=r.device_id,
            duration_ms=r.duration_ms, error_code=r.error_code, draft_id=r.draft_id,
            note_commit=r.note_commit) for r in rows]

    async def stats(self, since: datetime) -> ActivityStats:
        rows = [r for r in self._rows() if r.ts >= since]
        tools: dict[str, list[int]] = {}
        errors: dict[tuple[str, str, str], int] = {}
        fam: dict[str, list[int]] = {}
        for r in rows:
            bad = r.status not in OK_STATUSES
            t = tools.setdefault(r.tool, [0, 0])
            t[0] += 1
            t[1] += int(bad)
            if bad:
                key = (r.status, r.error_code or "", r.tool)
                errors[key] = errors.get(key, 0) + 1
            fam.setdefault(r.client_family, []).append(r.duration_ms)

        def pct(values: list[int], q: float) -> float:
            s = sorted(values)
            return float(s[min(len(s) - 1, int(q * len(s)))]) if s else 0.0

        return ActivityStats(
            since=since, total=len(rows),
            top_tools=[{"tool": k, "calls": v[0], "errors": v[1]} for k, v in
                       sorted(tools.items(), key=lambda kv: (-kv[1][0], kv[0]))[:10]],
            errors=[{"status": k[0], "error_code": k[1], "tool": k[2], "n": n} for k, n in
                    sorted(errors.items(), key=lambda kv: (-kv[1], kv[0][2]))[:10]],
            by_family=[{"client_family": k, "calls": len(v), "p50_ms": pct(v, 0.5),
                        "p95_ms": pct(v, 0.95)} for k, v in
                       sorted(fam.items(), key=lambda kv: -len(kv[1]))])


class SqlActivity:
    """Over the ``tool_call`` table (eval runs excluded)."""

    def __init__(self, engine: Callable[[], Any]) -> None:
        self._engine = engine

    async def recent(self, *, limit: int = 50,
                     before: datetime | None = None) -> Sequence[ActivityRow]:
        from sqlalchemy import text

        sql = ("SELECT ts, tool, status, client_family, upstream, client_connection_id, "
               "device_id, duration_ms, error_code, draft_id, note_commit FROM tool_call "
               "WHERE eval_run_id IS NULL AND ts < :before ORDER BY ts DESC LIMIT :limit")
        params: dict[str, Any] = {
            "limit": int(limit), "before": before or datetime.max.replace(tzinfo=UTC)}
        async with self._engine().connect() as conn:
            rows = (await conn.execute(text(sql), params)).all()
        return [ActivityRow(
            ts=r.ts, tool=r.tool, status=r.status, client_family=r.client_family,
            upstream=r.upstream, connection_id=r.client_connection_id, device_id=r.device_id,
            duration_ms=int(r.duration_ms or 0), error_code=r.error_code, draft_id=r.draft_id,
            note_commit=r.note_commit) for r in rows]

    async def stats(self, since: datetime) -> ActivityStats:
        from selfmcp_server.calllog.stats import collect

        st = await collect(self._engine(), since)
        return ActivityStats(since=since, total=st.total, top_tools=st.top_tools,
                             errors=st.errors, by_family=st.by_family)


class FileCatalog:
    """Curated manifests ``<dir>/*.yaml`` (content arrives in M4). Titles and descriptions
    are shown as data, never as panel wording."""

    def __init__(self, root: Path) -> None:
        self.root = root

    async def entries(self) -> Sequence[CatalogItem]:
        import yaml

        out: list[CatalogItem] = []
        if not self.root.is_dir():
            return out
        for path in sorted(self.root.glob("*.yaml")):
            if path.name.endswith(".catalog.yaml"):  # review records (ADR 0052), not entries
                continue
            try:
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                continue
            if isinstance(doc, dict) and isinstance(doc.get("id"), str):
                out.append(CatalogItem(doc["id"], str(doc.get("title") or doc["id"])[:80],
                                       str(doc.get("description") or "")[:200]))
        return out
