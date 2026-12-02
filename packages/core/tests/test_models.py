from selfmcp_core.db import migrate
from selfmcp_core.db.models import Base
from selfmcp_core.settings import Settings

M1_TABLES = {"owner", "oauth_client", "client_connection", "token", "auth_code", "upstream",
             "tool_catalog", "catalog_state", "tool_call", "auth_event", "job", "outbox",
             "note_chunk", "settings"}


def test_all_m1_tables_in_metadata():
    assert set(Base.metadata.tables) == M1_TABLES


def test_tool_call_partitioned_and_argless():
    t = Base.metadata.tables["tool_call"]
    assert t.dialect_options["postgresql"]["partition_by"] == "RANGE (ts)"
    assert "args" not in t.c and "args_hash" in t.c
    assert {c.name for c in t.primary_key.columns} == {"id", "ts"}


def test_single_linear_head():
    assert migrate.heads(Settings()) == ["0002_procrastinate"]
