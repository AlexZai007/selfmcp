"""Test helpers: throwaway release keys generated at test time, never written to the repo
(ADR 0074 #1; the real key is B8), and ``FakeAppOps`` (ADR 0076)."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from typing import Any

from nacl.signing import SigningKey

from selfmcp_core.contracts.releases import PublicKey, Release
from selfmcp_updater.minisign import public_key_of, sign
from selfmcp_updater.ports import HealthProbe


@dataclass(frozen=True)
class ThrowawayKey:
    secret: SigningKey
    public: PublicKey

    def sign(self, payload: bytes, trusted_comment: str = "selfmcp test release") -> str:
        return sign(payload, self.secret, self.public.key_id, trusted_comment)

    def sign_release(self, rel: Release) -> tuple[bytes, str]:
        raw = rel.to_bytes()
        return raw, self.sign(raw, f"seq:{rel.seq}")


def new_test_key() -> ThrowawayKey:
    secret = SigningKey.generate()
    return ThrowawayKey(secret=secret, public=public_key_of(secret, secrets.token_bytes(8)))


# ------------------------------------------------------------------ app ops fake

@dataclass
class FakeAppOps:
    """``ports.AppOps`` over the M6 fakes: the health gate is a ``FakeHealthGate`` (or a
    callable building one per probe), service instances restart when resumed."""

    gate: Any = None  # FakeHealthGate
    services: list[str] = field(default_factory=lambda: ["u_burst"])
    running: set[str] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)
    records: list[Any] = field(default_factory=list)
    fail_prepare: bool = False
    fail_record: int = 0  # the next N ``record`` calls fail (the app is still settling)
    probes: int = 0

    async def prepare_health(self) -> HealthProbe:
        self.calls.append("prepare")
        if self.fail_prepare:
            raise RuntimeError("app is down")
        self.probes += 1
        return HealthProbe(static_token=f"fake-static-{self.probes}",
                           oauth={"client_id": "c", "client_secret": "s",
                                  "refresh_token": f"r{self.probes}"},
                           connections=[f"conn-{self.probes}"], services=list(self.services))

    async def stop_runners(self) -> list[str]:
        self.calls.append("stop_runners")
        stopped = sorted(self.running)
        self.running.clear()
        return stopped

    async def resume_services(self) -> list[str]:
        self.calls.append("resume")
        self.running |= set(self.services)
        return list(self.services)

    def health_gate(self, probe: HealthProbe) -> Any:
        self.calls.append("health")
        return self.gate

    async def cleanup_health(self, probe: HealthProbe) -> None:
        self.calls.append("cleanup")

    async def record(self, row: Any) -> None:
        self.calls.append("record")
        if self.fail_record > 0:
            self.fail_record -= 1
            raise RuntimeError("exec: app container not running")
        self.records.append(row)
