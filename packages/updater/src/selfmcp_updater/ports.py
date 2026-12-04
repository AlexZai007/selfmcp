"""Ports of the driver beyond ``contracts.updater`` (ADR 0076): what the updater asks of
the running app. The real one execs ``selfmcp ops ...`` in the app container
(``compose.ComposeAppOps``); tests use ``testing.FakeAppOps``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from selfmcp_core.contracts.updater import HealthGate, UpdateHistoryRow


@dataclass
class HealthProbe:
    """Made by the *old* app before maintenance starts: a read-only static token, one
    OAuth grant of the updater's health client (the refresh token is rotated by each gate
    run, so a later gate uses the newest), and the service instances that were running.
    Kept in memory only; both grants are revoked when the run ends."""

    static_token: str | None = None
    oauth: dict[str, str] | None = None  # client_id, client_secret, refresh_token
    connections: list[str] = field(default_factory=list)  # revoked at the end
    services: list[str] = field(default_factory=list)
    vault: dict[str, Any] | None = None  # vaultd as the old version saw it (no secrets)

    def to_stdin(self) -> dict[str, Any]:
        return {"static_token": self.static_token, "oauth": self.oauth,
                "services": list(self.services), "vault": self.vault}


class AppOps(Protocol):
    async def prepare_health(self) -> HealthProbe: ...
    async def stop_runners(self) -> Sequence[str]:
        """Stop every connector runner (on-demand and service) through the orchestrator,
        so none restarts by itself; returns the instances stopped."""
    async def resume_services(self) -> Sequence[str]:
        """Start every service instance whose state is ``running`` again."""
    def health_gate(self, probe: HealthProbe) -> HealthGate: ...
    async def cleanup_health(self, probe: HealthProbe) -> None: ...
    async def record(self, row: UpdateHistoryRow) -> None:
        """Copy a finished run into ``update_run`` (panel history). Best effort."""
