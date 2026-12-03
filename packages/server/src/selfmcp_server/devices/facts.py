"""Fact vocabulary and validation (ARCH §5.5, IMP-3).

Facts are names, never secrets and never free text: keys come from ``FACT_KEYS``, values
must be single lowercase tokens (``SAFE_VALUE_RE``: no spaces, e.g. ``google-chrome``) with
no role or command word as a part (``safe_fact_value``), and ``os``/``shell`` take closed
lists. Everything else is dropped and never echoed back (IMP-3, IMP-6).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from selfmcp_core.contracts.devices import (
    FACT_DENY_PARTS,
    FACT_KEYS,
    FACT_VALUE_RE,
    DeviceFact,
    FactReport,
)
from selfmcp_core.contracts.devices import (
    safe_fact_value as safe_fact_value,
)
from selfmcp_core.contracts.types import FactKey, FactSource

CLOSED_VALUES: dict[str, frozenset[str]] = {
    "os": frozenset({"macos", "windows", "linux", "ios", "ipados", "android", "chromeos"}),
    "shell": frozenset({"bash", "zsh", "fish", "sh", "git-bash", "powershell", "pwsh",
                        "cmd"}),
}
SINGLE_VALUED = frozenset({"os", "os_version"})
MAX_VALUES_PER_KEY = 64
MAX_VALUES_TOTAL = 256

# One token, no role or command words: the shared rule lives in the core contract.
SAFE_VALUE_RE = FACT_VALUE_RE
DENY_PARTS = FACT_DENY_PARTS

# Device names: display only, but they appear in the overview, so they are restricted.
DEVICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}$")


def valid_device_name(name: str) -> str:
    name = name.strip()
    if not DEVICE_NAME_RE.match(name):
        raise ValueError("device name: 1-40 characters, letters, digits, space, . _ -")
    return name


def clean_facts(facts: Any, source: FactSource, now: datetime) -> FactReport:
    """Validate a ``{key: value | [values]}`` mapping. Unknown keys, non-strings, values
    outside the vocabulary and anything beyond the limits count as dropped."""
    if not isinstance(facts, Mapping):
        return FactReport(dropped=1)
    accepted: list[DeviceFact] = []
    dropped = 0
    for key, vals in facts.items():
        values: Sequence[Any] = [vals] if isinstance(vals, str) else (
            list(vals) if isinstance(vals, (list, tuple)) else [vals])
        if not isinstance(key, str) or key not in FACT_KEYS:
            dropped += len(values)
            continue
        fkey: FactKey = key  # type: ignore[assignment]
        seen: set[str] = set()
        for v in values:
            ok = (isinstance(v, str) and FACT_VALUE_RE.match(v) is not None
                  and safe_fact_value(v)
                  and (key not in CLOSED_VALUES or v in CLOSED_VALUES[key])
                  and v not in seen and len(seen) < MAX_VALUES_PER_KEY
                  and not (key in SINGLE_VALUED and seen)
                  and len(accepted) < MAX_VALUES_TOTAL)
            if ok:
                seen.add(v)
                accepted.append(DeviceFact(fkey, v, source, now))
            else:
                dropped += 1
    return FactReport(accepted=tuple(accepted), dropped=dropped)


def parse_fact_args(items: Sequence[str]) -> dict[str, list[str]]:
    """CLI form ``key=value`` (repeatable) → mapping."""
    out: dict[str, list[str]] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"expected key=value, got {item!r}")
        out.setdefault(key.strip(), []).append(value.strip())
    return out
