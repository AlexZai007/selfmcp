"""M6 operations history (ADR 0074): finished updates, backup/check runs, statistics
reports. Panel reads them; none is a source of truth for the updater (its state file is)
or for restic (its repository is). Maintenance mode is the ``settings`` row
``maintenance`` (``contracts.updater.MAINTENANCE_SETTING_KEY``), not a table."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, Date, DateTime, Index, Integer, Text, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base


class UpdateRunRow(Base):
    """One finished update (``contracts.updater.UpdateHistoryRow``)."""

    __tablename__ = "update_run"
    __table_args__ = (Index("ix_update_run_started_at", "started_at"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # "upd_..."
    from_version: Mapped[str] = mapped_column(Text)
    to_version: Mapped[str] = mapped_column(Text)
    to_seq: Mapped[int] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(Text)  # done|rolled_back|failed
    failed_phase: Mapped[str | None] = mapped_column(Text)
    error_scrubbed: Mapped[str | None] = mapped_column(Text)
    steps_json: Mapped[Any] = mapped_column(JSONB, server_default="[]")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BackupRunRow(Base):
    """One restic run (``contracts.backups.BackupRun``)."""

    __tablename__ = "backup_run"
    __table_args__ = (Index("ix_backup_run_kind_started_at", "kind", "started_at"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # "bkp_..."
    kind: Mapped[str] = mapped_column(Text)  # backup|check|forget|restore
    state: Mapped[str] = mapped_column(Text, server_default="running")
    snapshot_id: Mapped[str | None] = mapped_column(Text)
    bytes_added: Mapped[int | None] = mapped_column(BigInteger)
    sources: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    error_scrubbed: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StatsReportRow(Base):
    """One statistics payload per day, stored verbatim (the panel shows the last one)."""

    __tablename__ = "stats_report"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text)  # exact bytes sent (UTF-8 JSON)
    status: Mapped[str] = mapped_column(Text, server_default="pending")  # pending|sent|failed
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
