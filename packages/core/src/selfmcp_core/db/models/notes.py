"""Notes search index (ARCH §8.3)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Index, Integer, Text
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from selfmcp_core.db.models.base import Base
from selfmcp_core.db.types import Vector


class NoteChunk(Base):
    __tablename__ = "note_chunk"
    __table_args__ = (Index("ix_note_chunk_tsv", "tsv", postgresql_using="gin"),)

    path: Mapped[str] = mapped_column(Text, primary_key=True)
    chunk_no: Mapped[int] = mapped_column(Integer, primary_key=True)
    heading: Mapped[str] = mapped_column(Text, server_default="")
    text: Mapped[str] = mapped_column(Text)
    tsv: Mapped[Any | None] = mapped_column(TSVECTOR)
    embedding: Mapped[Any | None] = mapped_column(Vector())
    mtime: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sha: Mapped[str] = mapped_column(Text)  # commit that produced this chunk
