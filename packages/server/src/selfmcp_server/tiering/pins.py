"""Auto-pin algorithm (ARCH §3.5).

    score(t) = sum over calls in the last 14 d (status not denied/hallucinated, eval excluded)
               of 0.5 ** (age_days / 3)  +  2.0 if any call in the last 24 h
    pinned   = manual pins + top(score >= 1.0, K - |manual|)
    demote   : an auto pin with no call in 7 days is dropped
    cold start (no history at all): the built-in notes tools + connector tools whose
               manifest asks for it (first_party/curated only, max 2 per instance;
               ``coldstart.py``) - those that exist
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from selfmcp_core.contracts import CatalogEntry
from selfmcp_server.tiering.settings import TieringSettings


def compute_scores(usage: dict[str, list[datetime]], now: datetime,
                   s: TieringSettings) -> dict[str, float]:
    since = now - timedelta(days=s.window_days)
    out: dict[str, float] = {}
    for name, times in usage.items():
        score = 0.0
        recent = False
        for t in times:
            if t < since or t > now + timedelta(minutes=5):
                continue
            age_days = max((now - t).total_seconds(), 0.0) / 86400.0
            score += 0.5 ** (age_days / s.half_life_days)
            recent = recent or age_days <= 1.0
        if recent:
            score += s.recent_bonus
        if score > 0:
            out[name] = round(score, 6)
    return out


def last_calls(usage: dict[str, list[datetime]]) -> dict[str, datetime]:
    return {n: max(ts) for n, ts in usage.items() if ts}


def choose_auto_pins(active: Iterable[CatalogEntry], scores: dict[str, float],
                     usage: dict[str, list[datetime]], now: datetime,
                     s: TieringSettings, cold_start: list[str] | None = None) -> set[str]:
    entries = list(active)
    names = {e.exposed_name for e in entries}
    manual = {e.exposed_name for e in entries if e.pinned_manual}
    current = {e.exposed_name for e in entries if e.pinned_auto and not e.pinned_manual}
    room = max(min(s.pin_k, s.pin_max) - len(manual), 0)
    usage = {n: ts for n, ts in usage.items() if n in names and ts}
    if not usage:  # cold start: no history in the window (fresh install or idle 14 days)
        order = s.cold_start if cold_start is None else cold_start
        return set([n for n in order if n in names and n not in manual][:room])
    last = last_calls(usage)
    fresh = now - timedelta(days=s.demote_days)
    keep = {n for n in current if n in names and last.get(n, datetime.min.replace(
        tzinfo=now.tzinfo)) >= fresh}
    cands = {n for n, v in scores.items() if v >= s.threshold and n in names} | keep
    cands -= manual
    ranked = sorted(cands, key=lambda n: (-scores.get(n, 0.0), n))
    return set(ranked[:room])
