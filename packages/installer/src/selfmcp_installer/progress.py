"""Live progress and the problem list of one install run.

Owner rule (2026-12-06): the install finishes to the end no matter what. One failed item
(a file, a vault value, an MCP, an AI app) never stops it: it is recorded here, the run
goes on, and the last screen lists every problem with what to do about it.

- ``Meter``: a long job (upload, vault saves) as done / total items and bytes, the item
  being worked on, failures so far and a rough time left. The wizard shows it live.
- ``Problem`` / ``ProblemLog``: ``~/.selfmcp/problems.jsonl`` (owner-only, one JSON object
  per line, secret-shaped words masked; no values are ever passed in).
- ``start_meter`` / ``report_problem``: what a phase calls with its ``ui``. A bridge
  without the hooks (unit-test fakes, the e2e driver) still works: the meter just counts
  and a problem becomes a progress line.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROBLEMS_FILE = "problems.jsonl"
RETRY_LATER = "`selfmcp-install resume --retry-problems`"  # backticks: shown as code
RUN_LATER = f"Run: {RETRY_LATER}"


@dataclass
class Meter:
    """Done / total of one long job. Written by the phase, read by the wizard thread
    (plain attribute updates; a torn read only shows a number one step old)."""

    title: str
    total: int = 0
    total_bytes: int = 0
    unit: str = "files"
    done: int = 0
    done_bytes: int = 0
    failed: int = 0
    current: str = ""
    finished: bool = False
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    started: float = field(default=0.0)

    def __post_init__(self) -> None:
        if not self.started:
            self.started = self.clock()

    def begin(self, name: str) -> None:
        self.current = name

    def step(self, size: int = 0, *, ok: bool = True) -> None:
        self.done += 1
        self.done_bytes += max(0, size)
        if not ok:
            self.failed += 1

    def close(self) -> None:
        self.finished = True
        self.current = ""

    def fraction(self) -> float:
        if self.total_bytes > 0:
            return min(1.0, self.done_bytes / self.total_bytes)
        if self.total > 0:
            return min(1.0, self.done / self.total)
        return 1.0 if self.finished else 0.0

    def seconds_left(self) -> float | None:
        """Rough time left from the speed so far; None until there is enough to go on."""
        spent = self.clock() - self.started
        frac = self.fraction()
        if spent < 3.0 or frac <= 0.0 or frac >= 1.0:
            return None
        return spent * (1.0 - frac) / frac


def start_meter(ui: Any, title: str, *, total: int, total_bytes: int = 0,
                unit: str = "files") -> Meter:
    """A new meter shown by the wizard (when the bridge can show one)."""
    m = Meter(title, total=total, total_bytes=total_bytes, unit=unit)
    show = getattr(ui, "show_meter", None)
    if callable(show):
        show(m)
    return m


@dataclass(frozen=True)
class Problem:
    """One thing that did not work. ``fix`` is what to do: a command or a plain step."""

    item: str
    reason: str
    fix: str = RUN_LATER
    phase: str = ""
    install_id: str = ""
    at: str = ""


def report_problem(ui: Any, *, item: str, reason: str, fix: str = RUN_LATER) -> None:
    """Record a problem and go on. Never raises."""
    hook = getattr(ui, "problem", None)
    try:
        if callable(hook):
            hook(item=item, reason=reason, fix=fix)
        else:
            ui.progress(f"Problem: {item}: {reason}. What to do: {fix}")
    except Exception:  # noqa: S110 - a report must never be what stops the install
        pass


def _mask(text: str) -> str:
    from selfmcp_installer.daemon import mask_secrets

    return mask_secrets(" ".join(str(text).split()))[:600]


class ProblemLog:
    """``~/.selfmcp/problems.jsonl`` of one install (other installs' lines are ignored)."""

    def __init__(self, root: Path, install_id: str) -> None:
        self.path = root / PROBLEMS_FILE
        self.install_id = install_id

    def add(self, item: str, reason: str, fix: str = RUN_LATER, *,
            phase: str = "") -> Problem:
        p = Problem(item=_mask(item), reason=_mask(reason), fix=_mask(fix), phase=phase,
                    install_id=self.install_id,
                    at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(p), ensure_ascii=False) + "\n")
        return p

    def all(self) -> list[Problem]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[Problem] = []
        for line in lines:
            try:
                d = json.loads(line)
                p = Problem(**{k: str(d.get(k) or "") for k in Problem.__dataclass_fields__})
            except (ValueError, TypeError):
                continue
            if p.install_id == self.install_id:
                out.append(p)
        return out

    def archive(self) -> Path | None:
        """``resume --retry-problems``: keep the old list under a dated name."""
        if not self.path.exists():
            return None
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dest = self.path.with_name(f"problems.{stamp}.jsonl")
        os.replace(self.path, dest)
        return dest
