"""What the connector lifecycle consumes from other workstreams, as small protocols.

WS-C1 (manifest, trust, inference) and WS-C2 (orchestrator, bridge) land in parallel; this
module names exactly what WS-C3 needs from them so tests run against fakes and the real
implementations plug in through ``register`` without touching lifecycle code.
"""

from __future__ import annotations

import os
import secrets
import time
from collections.abc import Mapping, Sequence
from typing import Any, Literal, Protocol

from selfmcp_core.contracts.connectors import ConnectorManifest, SourceOrigin
from selfmcp_core.contracts.types import InputChannel, RunMode, Trust

# ------------------------------------------------------------------ WS-C1


class DeriveTrust(Protocol):
    """``selfmcp_core.connectors.trust.derive_trust`` with the running release's digest list
    already bound (``functools.partial(derive_trust, release=...)``)."""

    def __call__(self, origin: SourceOrigin, /) -> Trust: ...


InferOutcome = Literal["draft", "device_capability", "superseded", "unsupported",
                       "rejected"]


class Inferred(Protocol):
    """One item of WS-C1 ``infer(text, channel).items``, as far as the review backend needs
    it. ``owner_values`` (slot -> value) is filled only for the owner channel; the review
    backend never reads it for the model channel (ADR 0020 #13)."""

    @property
    def outcome(self) -> str: ...
    @property
    def detected_as(self) -> str: ...
    @property
    def reason(self) -> str | None: ...
    @property
    def catalog_id(self) -> str | None: ...
    @property
    def owner_values(self) -> Mapping[str, str]: ...
    @property
    def review_probes(self) -> Sequence[str]: ...
    @property
    def draft(self) -> dict[str, Any] | None: ...
    def public(self) -> dict[str, Any]: ...


class Infer(Protocol):
    """Offline inference: parsing + curated catalog + cached registry snapshot only."""

    def __call__(self, text: str, channel: InputChannel, /, *,
                 placement: Literal["auto", "server"] = "auto",
                 keep_values: bool = False) -> Sequence[Inferred]:
        """``placement="server"``: the owner moves a local MCP to the server (ADR 0085)."""
        ...


class ParseManifest(Protocol):
    """``selfmcp_core.connectors.manifest.parse_manifest`` (raises on invalid/trust keys)."""

    def __call__(self, raw: Mapping[str, Any], /) -> ConnectorManifest: ...


# ------------------------------------------------------------------ WS-C2


class Orchestrator(Protocol):
    """The subset of the WS-C2 orchestrator client the lifecycle drives."""

    async def install(self, instance_id: str, manifest: Mapping[str, Any]) -> str:
        """Run the install container; return the artifact digest that was built."""
        ...

    async def start(self, instance_id: str, *, run_mode: RunMode) -> None: ...
    async def stop(self, instance_id: str) -> None: ...

    async def trash_volumes(self, instance_id: str) -> str | None:
        """Copy every volume of the instance to server trash, verify, then remove it.
        Returns the trash path, None when the instance had no volumes. Raises on a failed
        verify (the volume is then kept)."""
        ...

    async def call_reserved(self, instance_id: str, tool: str,
                            arguments: Mapping[str, Any]) -> Any:
        """Call a reserved ``__*`` tool on the runner (app side only); returns the raw
        ``structuredContent`` exactly as the (untrusted) bridge sent it."""
        ...


class BridgeEvents(Protocol):
    """Long-poll of ``GET /events?after=<cursor>`` on one instance's bridge socket."""

    async def poll(self, instance_id: str, after: str | None,
                   ) -> tuple[Sequence[Any], str | None]: ...


# ------------------------------------------------------------------ owner session / probes


class OwnerVerifier(Protocol):
    """Password + TOTP check of the owner (M2a; passkeys in M3). The real one goes through
    the auth service's per-IP login window and lockout (the same limits as /authorize)."""

    def throttled(self, ip: str) -> float:
        """Seconds to wait before another try from ``ip``; 0 = allowed (and counted)."""
        ...

    async def verify(self, password: str, totp: str, *, ip: str) -> bool:
        """Check the factors; records the failure or success for ``ip``."""
        ...


class Prober(Protocol):
    """Network probes that run only when the owner opens the review (ADR 0020 #12)."""

    async def probe(self, hint: str) -> Mapping[str, Any]: ...


class NotifySink(Protocol):
    name: str

    async def send(self, title: str, text: str) -> None: ...


# ------------------------------------------------------------------ ids


_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid(now_ms: int | None = None) -> str:
    """26-char ULID (48-bit ms time + 80 random bits), sortable by creation time."""
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    value = (ms << 80) | int.from_bytes(os.urandom(10), "big")
    out = []
    for _ in range(26):
        out.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(out))


def setup_session_id() -> str:
    return f"st_{secrets.token_urlsafe(18)}"
