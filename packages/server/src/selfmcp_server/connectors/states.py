"""Instance lifecycle (ARCH §4.1). Every transition goes through ``check_transition``."""

from __future__ import annotations

from selfmcp_core.contracts.types import InstanceState

# Callable-tool states: a client may call tools of an instance only in these.
SERVING: frozenset[InstanceState] = frozenset({"ready", "stopped", "running", "degraded"})
# States in which a client gets the setup link instead of a tool result.
NEEDS_OWNER: frozenset[InstanceState] = frozenset({"needs_config", "auth_required",
                                                  "authenticating"})

_ANY_LIVE: frozenset[InstanceState] = frozenset({"error", "removed"})

TRANSITIONS: dict[InstanceState, frozenset[InstanceState]] = {
    "draft": frozenset({"installing"}),
    "installing": frozenset({"needs_config", "authenticating", "ready", "running"}),
    "needs_config": frozenset({"authenticating", "ready", "running"}),
    "authenticating": frozenset({"authenticating", "needs_config", "ready", "running"}),
    "ready": frozenset({"stopped", "running", "degraded", "auth_required", "installing",
                        "needs_config", "authenticating"}),
    "stopped": frozenset({"ready", "running", "degraded", "auth_required", "installing",
                          "needs_config", "authenticating"}),
    "running": frozenset({"ready", "stopped", "degraded", "auth_required", "installing",
                          "needs_config", "authenticating"}),
    "degraded": frozenset({"ready", "stopped", "running", "auth_required", "installing",
                           "needs_config", "authenticating"}),
    "auth_required": frozenset({"authenticating", "needs_config", "stopped"}),
    "error": frozenset({"installing", "needs_config", "authenticating", "stopped"}),
    "removed": frozenset(),
}


class InvalidTransition(ValueError):
    code = "invalid_transition"


def allowed(src: InstanceState, dst: InstanceState) -> bool:
    if src == "removed":
        return False
    return dst in TRANSITIONS[src] or dst in _ANY_LIVE


def check_transition(src: InstanceState, dst: InstanceState) -> None:
    if not allowed(src, dst):
        raise InvalidTransition(f"cannot go from {src} to {dst}")
