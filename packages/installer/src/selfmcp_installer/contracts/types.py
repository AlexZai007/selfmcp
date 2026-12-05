"""Shared literals of the M5 installer contracts (ADR 0061)."""

from __future__ import annotations

from typing import Literal

OsName = Literal["macos", "windows"]
OS_NAMES: tuple[OsName, ...] = ("macos", "windows")

# AI clients whose configs the installer reads and rewrites (ARCH §13.5, §13.8).
ClientId = Literal["claude_code", "claude_desktop", "cursor", "codex", "opencode"]
CLIENT_IDS: tuple[ClientId, ...] = ("claude_code", "claude_desktop", "cursor", "codex",
                                    "opencode")

# The 13 phases of ARCH §13.3, in order.
PhaseId = Literal["preflight", "wizard", "ssh", "provision", "owner", "scan", "filter",
                  "upload", "verify", "clients", "cleanup", "connectors", "recovery_kit"]
PHASE_ORDER: tuple[PhaseId, ...] = (
    "preflight", "wizard", "ssh", "provision", "owner", "scan", "filter", "upload",
    "verify", "clients", "cleanup", "connectors", "recovery_kit")
# Phases a Local install (`start --local`) skips: no SSH and no remote provisioning.
LOCAL_SKIPS: frozenset[PhaseId] = frozenset({"ssh"})

InstallMode = Literal["cloud", "local"]
