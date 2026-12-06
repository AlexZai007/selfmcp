"""Raw counts for the statistics payload, read from the server's own tables (ADR 0075).

Only counts and closed names leave this file; ``build_payload`` buckets them and drops
anything outside the published sets. Eval runs never count (ARCH §12.1).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from selfmcp_core import __version__
from selfmcp_core.contracts.stats import (
    BUILTIN_MODULES,
    CLIENT_FAMILIES,
    ERROR_KINDS,
    HeartbeatInputs,
    HeartbeatMode,
    StatsInputs,
)
from selfmcp_core.settings import DeployMode

# Popular connectors whose catalog ids may be counted: the curated catalog shipped in
# ``catalog/connectors`` (published in docs/TELEMETRY.md; a test keeps the two equal).
ALLOW_LIST: tuple[str, ...] = (
    "calculator", "everything", "fetch", "filesystem", "git", "markitdown", "memory",
    "sequential-thinking", "sqlite", "time")
# first-party connectors counted as built-in modules when installed (contracts.stats)
FIRST_PARTY_CONNECTORS: frozenset[str] = frozenset({"telegram", "mail"})


def ram_mb(meminfo: Path = Path("/proc/meminfo")) -> int:
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
    except (ValueError, OSError, AttributeError):
        return 0


def modules_on(registered: Iterable[str]) -> list[str]:
    """Short names of the built-in modules that are registered (``...modules.notes`` →
    ``notes``); everything else (an owner's connector) is not a module."""
    out = set()
    for name in registered:
        short = name.rsplit(".", 1)[-1]
        if short in BUILTIN_MODULES:
            out.add(short)
    return sorted(out)


async def collect(engine: AsyncEngine, *, mode: DeployMode, registered: Sequence[str],
                  now: datetime, host_os: str | None = None) -> StatsInputs:
    since = now - timedelta(days=1)
    async with engine.connect() as conn:
        families: dict[object, int] = dict((await conn.execute(text(
            "SELECT family, count(*) FROM client_connection WHERE revoked_at IS NULL "
            "GROUP BY family"))).all())
        errors: dict[object, int] = dict((await conn.execute(text(
            "SELECT status, count(*) FROM tool_call WHERE ts >= :since AND eval_run_id IS "
            "NULL AND status = ANY(:kinds) GROUP BY status"),
            {"since": since, "kinds": list(ERROR_KINDS)})).all())
        fixes = (await conn.execute(text(
            "SELECT count(*) FROM tool_call WHERE ts >= :since AND eval_run_id IS NULL "
            "AND cardinality(coalesce(normalize_fixes, '{}')) > 0"),
            {"since": since})).scalar_one()
        expired = (await conn.execute(text(
            "SELECT count(*) FROM outbox WHERE status = 'expired' AND expires_at >= :since"),
            {"since": since})).scalar_one()
        catalog_ids = [r[0] for r in (await conn.execute(text(
            "SELECT DISTINCT catalog_id FROM connector WHERE catalog_id IS NOT NULL"))).all()]
    by_family: dict[str, int] = {}
    for fam, n in families.items():  # an unknown family counts as "other"
        key = str(fam) if fam in CLIENT_FAMILIES else "other"
        by_family[key] = by_family.get(key, 0) + int(n)
    mods = set(modules_on(registered)) | (set(catalog_ids) & FIRST_PARTY_CONNECTORS)
    return StatsInputs(
        version=__version__, platform=host_os or sys.platform, ram_mb=ram_mb(), mode=mode,
        clients_by_family=by_family,
        modules_on=sorted(mods),
        errors_by_kind={str(k): int(v) for k, v in errors.items()},
        health={"hallucinated_calls": int(errors.get("hallucinated", 0)),
                "auto_fixes": int(fixes), "expired_drafts": int(expired),
                # no call records a zero-result search yet (ADR 0075 #6)
                "zero_result_searches": 0},
        catalog_ids_installed=[c for c in catalog_ids if c not in FIRST_PARTY_CONNECTORS])


async def collect_heartbeat(engine: AsyncEngine, *, mode: HeartbeatMode,
                            now: datetime) -> HeartbeatInputs:
    """The last hour, counts only (ADR 0105): AI client connections that were used (eval
    runs excluded) and their families, tool calls, installed connectors."""
    since = now - timedelta(hours=1)
    async with engine.connect() as conn:
        fams = [str(r[0]) for r in (await conn.execute(text(
            "SELECT family FROM client_connection WHERE revoked_at IS NULL AND "
            "eval_run_id IS NULL AND last_used_at >= :since"), {"since": since})).all()]
        calls = (await conn.execute(text(
            "SELECT count(*) FROM tool_call WHERE ts >= :since AND eval_run_id IS NULL"),
            {"since": since})).scalar_one()
        connectors = (await conn.execute(text("SELECT count(*) FROM connector"))).scalar_one()
    return HeartbeatInputs(
        version=__version__, mode=mode, active_clients=len(fams),
        families_used=sorted({f if f in CLIENT_FAMILIES else "other" for f in fams}),
        calls=int(calls), connectors=int(connectors))
