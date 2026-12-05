from selfmcp_core.db import migrate
from selfmcp_core.db.models import Base
from selfmcp_core.settings import Settings

M1_TABLES = {"owner", "oauth_client", "client_connection", "token", "auth_code", "upstream",
             "tool_catalog", "catalog_state", "tool_call", "auth_event", "job", "outbox",
             "note_chunk", "settings"}
M2A_TABLES = {"device", "device_fact", "connector", "connector_source", "connector_update",
              "connector_event", "notification_rule", "connector_audit"}


M3_TABLES = {"vault_meta", "vault_item", "vault_blob", "vault_slot", "passkey", "approval",
             "panel_session", "inbox_item", "push_subscription", "upstream_oauth_state",
             "connection_network"}
M4_TABLES = {"registry_snapshot", "registry_entry", "catalog_annotation", "file",
             "scaffold_project", "scaffold_test_run", "oci_registry_allow"}
M6_TABLES = {"update_run", "backup_run", "stats_report"}
M7_TABLES = {"space", "space_item", "share_link", "guest", "space_message", "note_provenance",
             "guest_login", "guest_token"}

def test_all_tables_in_metadata():
    assert set(Base.metadata.tables) == M1_TABLES | M2A_TABLES | M3_TABLES | M4_TABLES | M6_TABLES \
        | M7_TABLES


def test_tool_call_partitioned_and_argless():
    t = Base.metadata.tables["tool_call"]
    assert t.dialect_options["postgresql"]["partition_by"] == "RANGE (ts)"
    assert "args" not in t.c and "args_hash" in t.c
    assert {c.name for c in t.primary_key.columns} == {"id", "ts"}


def test_single_linear_head():
    assert migrate.heads(Settings()) == ["0012_vault_reveal_open"]
