"""Process hardening for the daemon (ARCH §6.4): no core dumps, not ptrace-dumpable.

Swap is switched off for the container by compose (``memswap_limit = mem_limit``); key
buffers are ``mlock``ed one by one in ``crypto.Key``. All of it is best effort and reported,
never silently assumed.
"""

from __future__ import annotations

import ctypes
import resource
import sys
from pathlib import Path
from typing import Any

PR_SET_DUMPABLE, PR_GET_DUMPABLE = 4, 3


def harden() -> dict[str, Any]:
    report: dict[str, Any] = {"core_limit_zero": False, "not_dumpable": False}
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        report["core_limit_zero"] = resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
    except (ValueError, OSError):
        pass
    if sys.platform.startswith("linux"):
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
            report["not_dumpable"] = libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) == 0
        except (OSError, AttributeError):
            pass
    report.update(cgroup_memory())
    from selfmcp_vaultd.crypto import Key

    probe = Key.random()
    report["key_mlock"] = probe.locked
    probe.wipe()
    return report


def cgroup_memory(root: str = "/sys/fs/cgroup") -> dict[str, Any]:
    """cgroup v2 limits as the kernel reports them: ``swap_max == 0`` means no swap."""
    out: dict[str, Any] = {}
    for name, key in (("memory.max", "memory_max"), ("memory.swap.max", "swap_max")):
        try:
            raw = (Path(root) / name).read_text().strip()
            out[key] = None if raw == "max" else int(raw)
        except (OSError, ValueError):
            continue
    return out
