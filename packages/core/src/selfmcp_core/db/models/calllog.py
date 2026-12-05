"""Tool call log (ARCH §12.1): monthly RANGE partitions on ``ts``. No args, only a hash."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base


class ToolCall(Base):
    __tablename__ = "tool_call"
    __table_args__ = (
        Index("ix_tool_call_ts", "ts"),
        Index("ix_tool_call_tool_ts", "tool", "ts"),
        Index("ix_tool_call_client_connection_id_ts", "client_connection_id", "ts"),
        # the writer's idempotency key (ADR 0073 #5); holds ``ts``, the partition key
        Index("ux_tool_call_ts_write_key", "ts", "write_key", unique=True),
        {"postgresql_partition_by": "RANGE (ts)"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True,
                                         server_default=func.now())
    call_id: Mapped[str] = mapped_column(Text)
    client_connection_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    client_family: Mapped[str] = mapped_column(Text)
    client_mode: Mapped[str] = mapped_column(Text)
    protocol_version: Mapped[str] = mapped_column(Text)
    tool: Mapped[str] = mapped_column(Text)
    upstream: Mapped[str | None] = mapped_column(Text)
    tier: Mapped[str] = mapped_column(Text)
    via: Mapped[str] = mapped_column(Text)  # direct|call_tool|direct_unlisted
    args_hash: Mapped[bytes] = mapped_column(LargeBinary)
    args_size: Mapped[int] = mapped_column(Integer)
    duration_ms: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(Text)
    result_size: Mapped[int] = mapped_column(Integer, server_default="0")
    draft_id: Mapped[str | None] = mapped_column(Text)
    job_id: Mapped[str | None] = mapped_column(Text)
    note_commit: Mapped[str | None] = mapped_column(Text)
    normalize_fixes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    eval_run_id: Mapped[str | None] = mapped_column(Text)
    principal_kind: Mapped[str] = mapped_column(Text, server_default="owner")
    device_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))  # ADR 0004
    principal_id: Mapped[str | None] = mapped_column(Text)  # v3 (F8); NULL = M1 row
    client_verified: Mapped[bool] = mapped_column(Boolean, server_default="false")
    # set once per row by the call-log writer; NULL on rows from before 0009
    write_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # M7 (migration 0011, ADR 0088): guest calls name their space and link
    space_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    link_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
