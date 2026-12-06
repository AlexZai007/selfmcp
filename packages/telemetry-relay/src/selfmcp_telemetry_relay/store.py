"""The collector's store (ADR 0105): SQLite in one file on a volume, one writer.

What is kept, and for how long:
- ``install``: install id, first and last UTC day seen, last heartbeat time rounded down to
  the minute. Kept while the install reports; nothing else about it.
- ``beat_hour``: (install id, hour) once per hour, for "online" charts. 35 days.
- ``install_day``: one row per install and UTC day with that day's heartbeat buckets
  (latest version and mode, the highest client/call buckets, the union of families).
  400 days.
- ``daily_report``: the daily payload as received, once per (daily id, day). 90 days,
  then folded into ``daily_agg`` (counts per day, field and value) and deleted.
No IP address, header or user agent is ever passed to this module.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from selfmcp_core.contracts.stats import (
    ACTIVE_BUCKETS,
    BUCKETS,
    Heartbeat,
    StatsPayload,
)

ONLINE_WINDOW = timedelta(minutes=70)
BEAT_HOURS_KEPT = 35
INSTALL_DAYS_KEPT = 400
RAW_DAILY_KEPT = 90

SCHEMA = """
CREATE TABLE IF NOT EXISTS install (
  install_id TEXT PRIMARY KEY, first_day TEXT NOT NULL, last_day TEXT NOT NULL,
  last_seen INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS beat_hour (
  install_id TEXT NOT NULL, hour INTEGER NOT NULL,
  PRIMARY KEY (install_id, hour)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS beat_hour_hour ON beat_hour (hour);
CREATE TABLE IF NOT EXISTS install_day (
  install_id TEXT NOT NULL, day TEXT NOT NULL, version TEXT NOT NULL, mode TEXT NOT NULL,
  active_clients TEXT NOT NULL, client_families TEXT NOT NULL, calls TEXT NOT NULL,
  connectors TEXT NOT NULL, PRIMARY KEY (install_id, day)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS install_day_day ON install_day (day);
CREATE TABLE IF NOT EXISTS daily_report (
  daily_id TEXT NOT NULL, day TEXT NOT NULL, payload TEXT NOT NULL,
  PRIMARY KEY (daily_id, day)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS daily_agg (
  day TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL, n INTEGER NOT NULL,
  PRIMARY KEY (day, field, value)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
"""


def _higher(a: str, b: str, order: tuple[str, ...]) -> str:
    return a if order.index(a) >= order.index(b) else b


def _hour(t: datetime) -> int:
    return int(t.timestamp()) // 3600


def payload_facets(p: dict[str, Any]) -> Iterable[tuple[str, str]]:
    """(field, value) pairs of a daily payload, for the aggregates kept after 90 days."""
    for f in ("version", "os_bucket", "ram_bucket", "mode"):
        yield f, str(p[f])
    for m in p["modules"]:
        yield "modules", m
    for c in p["catalog_ids_allow_listed"]:
        yield "catalog", c
    for fam, b in p["client_family_buckets"].items():
        yield f"clients.{fam}", b
    for k, b in p["error_kinds"].items():
        yield f"errors.{k}", b
    for k, b in p["health_counters"].items():
        yield f"health.{k}", b


@dataclass(frozen=True)
class Overview:
    installs: int
    new_today: int
    online: int
    dau: int
    wau: int
    mau: int


class CollectorStore:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ---------------------------------------------------------------- writes
    def add_heartbeat(self, hb: Heartbeat, now: datetime) -> bool:
        """Store one heartbeat; ``False`` when this install already beat this hour."""
        day, hour = now.date().isoformat(), _hour(now)
        minute = int(now.timestamp()) // 60 * 60
        fams = ",".join(sorted(hb.client_families))
        with self.lock:
            cur = self.db.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                fresh = cur.execute(
                    "INSERT OR IGNORE INTO beat_hour (install_id, hour) VALUES (?, ?)",
                    (hb.install_id, hour)).rowcount == 1
                cur.execute(
                    "INSERT INTO install (install_id, first_day, last_day, last_seen) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (install_id) DO UPDATE SET "
                    "last_day = max(last_day, excluded.last_day), "
                    "last_seen = max(last_seen, excluded.last_seen)",
                    (hb.install_id, day, day, minute))
                if fresh:
                    old = cur.execute(
                        "SELECT active_clients, client_families, calls FROM install_day "
                        "WHERE install_id = ? AND day = ?", (hb.install_id, day)).fetchone()
                    active: str = hb.active_clients
                    calls: str = hb.calls
                    if old is not None:
                        active = _higher(active, old[0], ACTIVE_BUCKETS)
                        calls = _higher(calls, old[2], BUCKETS)
                        fams = ",".join(sorted(set(filter(None, old[1].split(",")))
                                               | set(hb.client_families)))
                    cur.execute(
                        "INSERT OR REPLACE INTO install_day (install_id, day, version, mode, "
                        "active_clients, client_families, calls, connectors) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (hb.install_id, day, hb.version, hb.mode, active, fams, calls,
                         hb.connectors))
                cur.execute("COMMIT")
            except BaseException:
                cur.execute("ROLLBACK")
                raise
        return fresh

    def add_daily(self, p: StatsPayload, now: datetime) -> bool:
        body = json.dumps(p.to_json(), sort_keys=True, separators=(",", ":"))
        with self.lock:
            return self.db.execute(
                "INSERT OR IGNORE INTO daily_report (daily_id, day, payload) VALUES (?, ?, ?)",
                (p.daily_id, now.date().isoformat(), body)).rowcount == 1

    def prune(self, now: datetime) -> None:
        """Retention (docs/TELEMETRY.md). Cheap; the app runs it at most once a day."""
        today = now.date()
        old_raw = (today - timedelta(days=RAW_DAILY_KEPT)).isoformat()
        with self.lock:
            cur = self.db.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                agg: Counter[tuple[str, str, str]] = Counter()
                for day, payload in cur.execute(
                        "SELECT day, payload FROM daily_report WHERE day < ?", (old_raw,)):
                    agg[(day, "reports", "all")] += 1
                    for f, v in payload_facets(json.loads(payload)):
                        agg[(day, f, v)] += 1
                for (day, f, v), n in agg.items():
                    cur.execute("INSERT INTO daily_agg (day, field, value, n) VALUES "
                                "(?, ?, ?, ?) ON CONFLICT (day, field, value) DO UPDATE SET "
                                "n = n + excluded.n", (day, f, v, n))
                cur.execute("DELETE FROM daily_report WHERE day < ?", (old_raw,))
                cur.execute("DELETE FROM beat_hour WHERE hour < ?",
                            (_hour(now) - BEAT_HOURS_KEPT * 24,))
                cur.execute("DELETE FROM install_day WHERE day < ?",
                            ((today - timedelta(days=INSTALL_DAYS_KEPT)).isoformat(),))
                cur.execute("INSERT OR REPLACE INTO meta (key, value) VALUES "
                            "('pruned', ?)", (today.isoformat(),))
                cur.execute("COMMIT")
            except BaseException:
                cur.execute("ROLLBACK")
                raise

    def pruned_on(self) -> str | None:
        r = self._one("SELECT value FROM meta WHERE key = 'pruned'")
        return r[0] if r else None

    # ---------------------------------------------------------------- reads
    def _one(self, sql: str, args: tuple[Any, ...] = ()) -> Any:
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple[Any, ...] = ()) -> list[Any]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def overview(self, now: datetime) -> Overview:
        today = now.date()

        def active_since(days: int) -> int:
            since = (today - timedelta(days=days - 1)).isoformat()
            return int(self._one("SELECT count(DISTINCT install_id) FROM install_day "
                                 "WHERE day >= ?", (since,))[0])

        online_since = int((now - ONLINE_WINDOW).timestamp())
        return Overview(
            installs=int(self._one("SELECT count(*) FROM install")[0]),
            new_today=int(self._one("SELECT count(*) FROM install WHERE first_day = ?",
                                    (today.isoformat(),))[0]),
            online=int(self._one("SELECT count(*) FROM install WHERE last_seen >= ?",
                                 (online_since,))[0]),
            dau=active_since(1), wau=active_since(7), mau=active_since(30))

    def days(self, now: datetime, n: int) -> list[date]:
        today = now.date()
        return [today - timedelta(days=n - 1 - i) for i in range(n)]

    def per_day(self, now: datetime, n: int) -> dict[str, list[int]]:
        """New installs and active installs per UTC day, oldest first."""
        days = self.days(now, n)
        first = days[0].isoformat()
        new = dict(self._all("SELECT first_day, count(*) FROM install WHERE first_day >= ? "
                             "GROUP BY first_day", (first,)))
        active = dict(self._all("SELECT day, count(DISTINCT install_id) FROM install_day "
                                "WHERE day >= ? GROUP BY day", (first,)))
        reports = dict(self._all("SELECT day, count(*) FROM daily_report WHERE day >= ? "
                                 "GROUP BY day", (first,)))
        return {"new": [int(new.get(d.isoformat(), 0)) for d in days],
                "active": [int(active.get(d.isoformat(), 0)) for d in days],
                "reports": [int(reports.get(d.isoformat(), 0)) for d in days]}

    def online_hours(self, now: datetime, hours: int) -> list[tuple[datetime, int]]:
        """Installs that sent a heartbeat in each finished UTC hour, oldest first (the
        current hour is still filling up, so it is left out)."""
        end = _hour(now) - 1
        got = dict(self._all("SELECT hour, count(*) FROM beat_hour WHERE hour > ? "
                             "GROUP BY hour", (end - hours,)))
        return [(datetime.fromtimestamp(h * 3600, UTC), int(got.get(h, 0)))
                for h in range(end - hours + 1, end + 1)]

    def latest_rows(self, now: datetime, days: int = 7) -> list[tuple[Any, ...]]:
        """Each install active in the last ``days``: its latest day's row, with the union
        of families over the window."""
        since = (now.date() - timedelta(days=days - 1)).isoformat()
        rows = self._all(
            "SELECT install_id, day, version, mode, active_clients, client_families, calls, "
            "connectors FROM install_day WHERE day >= ? ORDER BY day", (since,))
        latest: dict[str, list[Any]] = {}
        for r in rows:
            fams = set(filter(None, r[5].split(",")))
            if r[0] in latest:
                fams |= latest[r[0]][5]
            latest[r[0]] = [*r[:5], fams, *r[6:]]
        return [tuple(v) for v in latest.values()]

    def breakdown(self, now: datetime, days: int = 7) -> dict[str, Counter[str]]:
        out: dict[str, Counter[str]] = {k: Counter() for k in (
            "version", "mode", "active_clients", "client_families", "calls", "connectors")}
        for _, _, version, mode, active, fams, calls, conns in self.latest_rows(now, days):
            out["version"][version] += 1
            out["mode"][mode] += 1
            out["active_clients"][active] += 1
            out["calls"][calls] += 1
            out["connectors"][conns] += 1
            for f in fams:
                out["client_families"][f] += 1
        return out

    def retention(self, now: datetime, after_days: int) -> tuple[int, int]:
        """(installs first seen at least ``after_days`` ago, of them: seen again
        ``after_days`` or more days after the first day)."""
        cutoff = (now.date() - timedelta(days=after_days)).isoformat()
        rows = self._all("SELECT first_day, last_day FROM install WHERE first_day <= ?",
                         (cutoff,))
        kept = sum(1 for f, last in rows
                   if (date.fromisoformat(last) - date.fromisoformat(f)).days >= after_days)
        return len(rows), kept

    def report_facets(self, now: datetime, days: int = 7) -> dict[str, Counter[str]]:
        """Daily reports of the last ``days``: how many reports carried each value."""
        since = (now.date() - timedelta(days=days - 1)).isoformat()
        out: dict[str, Counter[str]] = {}
        for (payload,) in self._all("SELECT payload FROM daily_report WHERE day >= ?",
                                    (since,)):
            for f, v in payload_facets(json.loads(payload)):
                out.setdefault(f, Counter())[v] += 1
        return out

    def dump_text(self) -> str:
        """Every stored value as text (tests: prove what is and is not stored)."""
        parts: list[str] = []
        with self.lock:
            for (name,) in self.db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                for row in self.db.execute(f'SELECT * FROM "{name}"'):  # noqa: S608
                    parts.append(" ".join(map(str, row)))
        return "\n".join(parts)
