"""Postgres column types not shipped by SQLAlchemy."""

from __future__ import annotations

from typing import Any

from sqlalchemy.types import UserDefinedType

EMBEDDING_DIM = 384  # multilingual-e5-small; column unused until the embedder decision (M3)


class Vector(UserDefinedType[Any]):
    """pgvector ``vector(n)``; values are handled by the embedder module, not the ORM."""

    cache_ok = True

    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        self.dim = dim

    def get_col_spec(self, **_kw: Any) -> str:
        return f"vector({self.dim})"


def _register_reflection() -> None:
    from sqlalchemy.dialects.postgresql import base as pg_base

    pg_base.ischema_names.setdefault("vector", Vector)


_register_reflection()
