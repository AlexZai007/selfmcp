"""What the app knows about backups (ADR 0078): the runner's plan, the run history, and
the app-side restore steps (keys, connectors).

- ``build_plan``: the backup target and its credentials from the setup state (sealed by
  the app server key, ADR 0071/0072), the restic password, the connector volumes whose
  manifest says ``backup: true``, the app version and migration head. Printed only to
  the runner's stdin (``selfmcp backup plan --json``).
- ``record``: a runner result into ``backup_run``; a successful backup also sets the
  setup state's ``verified_at`` (the installer's verify phase reads it). A backup made
  while the wrapped key file lacked a current key (made while the vault was locked) is
  recorded ``failed`` with its snapshot id: a restore from it would lose that key.
- ``close_restored_drafts``: after a restore, every draft the snapshot left ``pending``
  or ``sending`` is closed (``failed`` / ``restored``) with an Inbox notice: it may have
  gone out after the snapshot, and the send ledger only knows sends before it.
- ``reinstall_connectors``: after a restore, every local-source instance is built again
  from its restored source and must produce the pinned artifact digest; a different
  digest holds the instance behind an update proposal (registry rule, ADR 0020).
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import text

from selfmcp_core import __version__
from selfmcp_core.contracts.backups import BACKUP_KINDS

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

# written by `plan`, read by `record`; in the app-owned secrets folder (the runner, root,
# owns backup/ on a restored host); not a key and not backed up
KEYS_STATE = "backup-keys-state.json"
KEYS_STALE = ("the snapshot was made, but the wrapped server keys lack a key made while "
              "the vault was locked; unlock the vault once (the keys are wrapped again) "
              "and the next backup is complete")
RESTORED_DRAFT = {"error": "restored from a backup: this draft may already have been sent "
                  "after the backup was made, so it was closed; ask for a new one if it "
                  "is still needed", "code": "restored"}
ORCH_PREFIX_ENV = "SELFMCP_ORCH_PREFIX"  # the orchestrator's volume name prefix
FILES_OPT_IN_ENV = "SELFMCP_BACKUP_FILES"


class BackupNotConfigured(RuntimeError):
    pass


def _setup_state(ctx: AppContext) -> dict[str, Any]:
    from selfmcp_server.setup_api.store import SetupStore

    return SetupStore(ctx.settings.data_dir / "setup").load()


def _unseal(ctx: AppContext, blob: str, aad: bytes) -> str:
    from selfmcp_server.auth import get_service

    raw: bytes = get_service(ctx).key.decrypt(base64.b64decode(blob), aad)
    return raw.decode("utf-8")


def target_record(ctx: AppContext) -> dict[str, Any]:
    b = _setup_state(ctx).get("backup") or {}
    if b.get("kind") not in BACKUP_KINDS:
        raise BackupNotConfigured("no backup target is set on this server")
    return dict(b)


async def migration_head(ctx: AppContext) -> str:
    from selfmcp_core.db.engine import create_engine

    engine = create_engine(ctx.settings)
    try:
        async with engine.connect() as c:
            row = (await c.execute(text("SELECT version_num FROM alembic_version"))).first()
            return str(row[0]) if row else "unknown"
    finally:
        await engine.dispose()


def volume_name(instance: str, name: str) -> str:
    """The orchestrator's ``conn_volume`` (``<prefix>-conn-<instance>-<name>``)."""
    return "-".join((os.environ.get(ORCH_PREFIX_ENV, "selfmcp"), "conn", instance, name))


async def backup_volumes(ctx: AppContext) -> list[dict[str, Any]]:
    """Volumes of live local-source instances whose manifest says ``backup: true``."""
    try:
        from selfmcp_server.connectors import module_source
        src = module_source(ctx)
    except (ImportError, KeyError):
        return []
    out: list[dict[str, Any]] = []
    async with src() as mod:
        conns = {c.id: c for c in await mod.registry.store.connectors()}
        for inst in await mod.registry.instances():
            conn = conns.get(inst.connector_id)
            if conn is None or inst.state in ("removed", "draft") \
                    or conn.source_kind == "remote":
                continue
            for v in conn.manifest_json.get("volumes") or []:
                if isinstance(v, Mapping) and v.get("backup") is True:
                    out.append({"instance": inst.id, "name": str(v["name"]),
                                "volume": volume_name(inst.id, str(v["name"])),
                                "size_mb": int(v.get("size_mb") or 100)})
    return out


def target_plan(ctx: AppContext) -> dict[str, Any]:
    """The target part of the plan: settings, unsealed secrets, restic password."""
    from selfmcp_server.setup_api.service import _AAD_BACKUP, _AAD_RESTIC

    b = target_record(ctx)
    if b["kind"] == "none":
        raise BackupNotConfigured("backups are switched off (\"no backups\" was chosen)")
    secrets = json.loads(_unseal(ctx, b["secrets"], _AAD_BACKUP)) if b.get("secrets") else {}
    return {"v": 1, "target": {"kind": b["kind"], "settings": dict(b.get("settings") or {})},
            "secrets": secrets, "restic_password": _unseal(ctx, b["restic"], _AAD_RESTIC),
            "files_opt_in": os.environ.get(FILES_OPT_IN_ENV, "") in ("1", "true", "yes")}


async def build_plan(ctx: AppContext) -> dict[str, Any]:
    plan = target_plan(ctx)
    _ensure_dirs(ctx.settings.data_dir)
    keys = _save_keys_state(ctx)
    return {**plan, "keys_fresh": keys["fresh"], "volumes": await backup_volumes(ctx),
            "app_version": __version__,
            "migration_head": await migration_head(ctx)}


def _save_keys_state(ctx: AppContext) -> dict[str, Any]:
    """Whether ``server.key.wrapped`` holds the current key set, as of the plan (just
    before the snapshot); ``record`` reads it back."""
    from selfmcp_server.ops.backup.keys import key_set_state

    state = key_set_state(ctx.settings.secrets_dir)
    out = ctx.settings.secrets_dir / KEYS_STATE
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, out)
    return state


def _keys_fresh(ctx: AppContext) -> bool:
    from selfmcp_server.ops.backup.keys import key_set_state

    try:
        return bool(json.loads((ctx.settings.secrets_dir / KEYS_STATE).read_text())["fresh"])
    except (OSError, ValueError, KeyError, TypeError):
        return bool(key_set_state(ctx.settings.secrets_dir)["fresh"])


def _ensure_dirs(data_dir: Path) -> None:
    """The send ledger folder exists before the first send: an empty ledger is a valid
    state and must not fail the run as a missing required source."""
    (data_dir / "outbox" / "sent").mkdir(parents=True, exist_ok=True)


def judge(run: Mapping[str, Any], *, keys_fresh: bool) -> tuple[str, str | None]:
    """(state, error) to record: an ok backup whose wrapped keys lacked a current key is
    recorded ``failed`` (its snapshot id is kept; a restore from it would lose a key)."""
    state, error = str(run["state"]), run.get("error")
    if run.get("kind") == "backup" and state == "ok" and not keys_fresh:
        return "failed", KEYS_STALE
    return state, (str(error) if error is not None else None)


async def record(ctx: AppContext, run: Mapping[str, Any]) -> None:
    from selfmcp_core.db.engine import create_engine

    def ts(v: Any) -> datetime | None:
        return datetime.fromisoformat(v) if isinstance(v, str) else None

    state, error = judge(run, keys_fresh=run.get("kind") != "backup" or _keys_fresh(ctx))
    row = {"id": str(run["id"]), "kind": str(run["kind"]), "state": state,
           "snapshot_id": run.get("snapshot_id"), "bytes_added": run.get("bytes_added"),
           "sources": [str(s) for s in run.get("sources") or []],
           "error_scrubbed": error, "started_at": ts(run.get("started_at")),
           "finished_at": ts(run.get("finished_at"))}
    engine = create_engine(ctx.settings)
    try:
        async with engine.begin() as c:
            await c.execute(text(
                "INSERT INTO backup_run (id, kind, state, snapshot_id, bytes_added, sources, "
                "error_scrubbed, started_at, finished_at) VALUES (:id, :kind, :state, "
                ":snapshot_id, :bytes_added, :sources, :error_scrubbed, "
                "COALESCE(:started_at, now()), :finished_at) ON CONFLICT (id) DO UPDATE SET "
                "state = EXCLUDED.state, snapshot_id = EXCLUDED.snapshot_id, "
                "bytes_added = EXCLUDED.bytes_added, error_scrubbed = EXCLUDED.error_scrubbed, "
                "finished_at = EXCLUDED.finished_at"), row)
    finally:
        await engine.dispose()
    finished = row["finished_at"]
    if row["kind"] == "backup" and row["state"] == "ok" and isinstance(finished, datetime):
        await _mark_verified(ctx, finished)


async def _mark_verified(ctx: AppContext, when: datetime) -> None:
    from selfmcp_server.setup_api.store import SetupStore

    store = SetupStore(ctx.settings.data_dir / "setup")

    def save(d: dict[str, Any]) -> None:
        if isinstance(d.get("backup"), dict) and d["backup"].get("kind") not in (None, "none"):
            d["backup"]["verified_at"] = when.isoformat()

    await store.update(save)


async def history(ctx: AppContext, limit: int = 20) -> list[dict[str, Any]]:
    from selfmcp_core.db.engine import create_engine

    engine = create_engine(ctx.settings)
    try:
        async with engine.connect() as c:
            rows = (await c.execute(text(
                "SELECT id, kind, state, snapshot_id, bytes_added, sources, error_scrubbed, "
                "started_at, finished_at FROM backup_run ORDER BY started_at DESC LIMIT :n"),
                {"n": limit})).mappings().all()
    finally:
        await engine.dispose()
    return [dict(r) for r in rows]


async def close_restored_drafts(ctx: AppContext) -> dict[str, Any]:
    """Close every draft the restored database still has ``pending`` or ``sending``.

    The snapshot may predate the send: the database says ``pending`` but the message went
    out after the backup, and the restored send ledger has no marker for it. Approving
    it again could send it twice, so it is closed, never sent; the owner gets one Inbox
    notice per draft and asks the AI again if it is still needed."""
    from selfmcp_core.contracts.inbox import InboxItem
    from selfmcp_core.ids import inbox_notice_id
    from selfmcp_server.modules.outbox.service import OutboxService

    outbox = ctx.services.outbox
    if not isinstance(outbox, OutboxService):
        return {"closed": [], "note": "the outbox is not active in this configuration"}
    closed: list[str] = []
    seen: set[str] = set()
    try:
        now = outbox.clock.now()
        for status in ("pending", "sending"):
            while True:
                rows = [r for r in await outbox.store.list(status, 200)
                        if r.id not in seen]
                if not rows:
                    break
                for row in rows:
                    seen.add(row.id)
                    if not await outbox.store.transition(row.id, status, "failed",
                                                         result=dict(RESTORED_DRAFT)):
                        continue  # changed under us (nothing can send during a restore)
                    closed.append(row.id)
                    inbox = outbox._inbox()
                    if inbox is None:
                        continue
                    await inbox.add(InboxItem(
                        id=inbox_notice_id(), kind="notice", topic="draft.restored",
                        status="pending", created_at=now, principal_id=row.principal_id,
                        connection_id=row.connection_id,
                        body={"draft_id": row.id, "tool": row.exposed_name,
                              "title": row.title, "upstream_id": row.upstream_id,
                              "was": status},
                        dedupe_key=f"draft.restored:{row.id}"))
    finally:
        engine = getattr(ctx, "_engine", None)
        if engine is not None:
            await engine.dispose()
    return {"closed": closed}


async def reinstall_connectors(ctx: AppContext) -> list[dict[str, Any]]:
    from selfmcp_server.connectors import module_source

    out: list[dict[str, Any]] = []
    async with module_source(ctx)() as mod:
        reg = mod.registry
        conns = {c.id: c for c in await reg.store.connectors()}
        for inst in await reg.instances():
            conn = conns.get(inst.connector_id)
            if conn is None or inst.state in ("removed", "draft") \
                    or conn.source_kind == "remote":
                continue
            before = inst.state
            try:
                if inst.state != "error":
                    await reg.set_state(inst.id, "error", reason="restored from a backup; "
                                        "building again from the pinned source")
                after = await reg.retry_install(inst.id, actor="restore")
                out.append({"instance": inst.id, "before": before, "state": after.state,
                            "pinned": conn.artifact_digest,
                            "error": after.last_error})
            except Exception as exc:
                out.append({"instance": inst.id, "before": before, "state": "error",
                            "pinned": conn.artifact_digest,
                            "error": f"{type(exc).__name__}: {exc}"[:300]})
    return out


def summarize(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Last backup and check, for the panel and ``selfmcp backup status``."""
    def last(kind: str, state: str | None = None) -> Mapping[str, Any] | None:
        for r in runs:
            if r["kind"] == kind and (state is None or r["state"] == state):
                return r
        return None

    return {"last_backup": last("backup"), "last_ok_backup": last("backup", "ok"),
            "last_check": last("check")}
