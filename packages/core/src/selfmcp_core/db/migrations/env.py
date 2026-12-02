"""Alembic environment. Migrations run with sync psycopg 3 (multi-statement SQL works)."""

from __future__ import annotations

from typing import Any

from alembic import context
from sqlalchemy import engine_from_config, pool
from sqlalchemy.dialects.postgresql import TSVECTOR

from selfmcp_core.db.models import Base
from selfmcp_core.db.types import Vector

config = context.config
target_metadata = Base.metadata

# Tables owned outside the ORM: procrastinate's own tables and tool_call partitions.
_FOREIGN_PREFIXES = ("procrastinate_", "tool_call_")


def include_object(obj: Any, name: str | None, type_: str, reflected: bool,
                   compare_to: Any) -> bool:
    if type_ == "table" and reflected and compare_to is None and name:
        return not name.startswith(_FOREIGN_PREFIXES)
    return True


def compare_type(_ctx: Any, _inspected_col: Any, metadata_col: Any, inspected_type: Any,
                 metadata_type: Any) -> bool | None:
    # Reflection does not know pgvector; tsvector compares noisily. Trust the migration.
    if isinstance(metadata_type, (Vector, TSVECTOR)):
        return False
    return None


def _configure(**kw: Any) -> None:
    context.configure(target_metadata=target_metadata, include_object=include_object,
                      compare_type=compare_type, **kw)


def run_offline() -> None:
    _configure(url=config.get_main_option("sqlalchemy.url"), literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    engine = engine_from_config(config.get_section(config.config_ini_section) or {},
                                prefix="sqlalchemy.", poolclass=pool.NullPool)
    with engine.connect() as conn:
        _configure(connection=conn)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_offline()
else:
    run_online()
