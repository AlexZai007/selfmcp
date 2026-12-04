"""Owner Inbox and session taint: small seams between gateway, connectors, outbox and panel
(PLAN M3; ARCH §4.6, §4.10, §7.3; ADR 0036, ADR 0040).

Drafts live in ``outbox`` and update proposals in ``connector_update``; the Inbox table
holds what has no other home: upstream questions and notices. The panel Inbox screen
shows all of them together.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol
from uuid import UUID

InboxKind = Literal["question", "notice"]
InboxStatus = Literal["pending", "answered", "declined", "handed", "expired", "dismissed"]
# Core-written topics; a title is derived from the topic, never from model/connector text.
InboxTopic = Literal[
    "upstream.question",   # form or URL elicitation from a connector (ADR 0036)
    "draft.expiring", "draft.expired",
    "draft.restored",      # closed by a restore: it may have gone out after the snapshot
    "vault.locked",
    "connector.error", "connector.update",
    "auth.new_network",    # IMP-9: a token used from a network not seen before
    "device.pending",
    # M4 (ADR 0050)
    "catalog.effects",     # effect proposals waiting for a (bulk) review
    "registry.snapshot",   # registry snapshot import failed / is stale
    "scaffold.install",    # an AI-scaffolded connector waits for install review
    "catalog.hold",        # a tool was quarantined or its definition changed (M4 integration)
    # M6 (ADR 0082): written when the updater records a finished run that did not apply
    "update.rolled_back", "update.failed",
]
TaintReason = Literal["untrusted_content", "sensitive_output", "scaffold_write"]


@dataclass(frozen=True)
class InboxItem:
    id: str  # "q_..." for questions, "n_..." for notices
    kind: InboxKind
    topic: InboxTopic
    status: InboxStatus
    created_at: datetime
    expires_at: datetime | None = None
    upstream_id: str | None = None
    principal_id: str = "owner"
    connection_id: UUID | None = None
    # Scrubbed, display-only payload (question text, schema, hosts, draft id, network).
    body: Mapping[str, Any] = field(default_factory=dict, repr=False)
    dedupe_key: str | None = None  # same key while pending = same item
    decided_at: datetime | None = None
    decided_via: str | None = None  # inbox:panel | inbox:cli | client


class Inbox(Protocol):
    async def add(self, item: InboxItem) -> InboxItem: ...  # returns the existing one on dedupe
    async def get(self, item_id: str) -> InboxItem | None: ...
    async def list(self, *, status: InboxStatus | None = "pending",
                   kinds: Sequence[InboxKind] | None = None,
                   limit: int = 50) -> Sequence[InboxItem]: ...
    async def resolve(self, item_id: str, status: InboxStatus, *, via: str,
                      expect: InboxStatus = "pending") -> bool: ...  # compare-and-set
    async def count_pending(self) -> int: ...


class TaintTracker(Protocol):
    """Session taint per client connection (ARCH §4.10, ADR 0020 #15/#16).

    ``gateway/taint.py`` marks a connection after it read untrusted or ``sensitive_output``
    content; while tainted, calls to networked ``community``/``user``/``ai`` instances and
    scaffold writes become drafts. Persisted in ``client_connection.tainted_until``.
    """

    async def mark(self, connection_id: UUID, reason: TaintReason, *,
                   until: datetime | None = None) -> datetime: ...
    async def tainted(self, connection_id: UUID) -> TaintReason | None: ...
    async def clear(self, connection_id: UUID) -> None: ...  # owner action in the panel
