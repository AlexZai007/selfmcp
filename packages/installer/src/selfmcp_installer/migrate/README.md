# migrate/ (WS-Migrate)

Purpose: turn the AI clients' MCP entries into connector drafts, device capabilities and
first-party offers through the shared `selfmcp_core.connectors.infer` (ARCH §4.14 (5),
§13.5), then push them to the server in phase 8 (ADR 0065).

Interface:
- `load_catalog(curated_dir, connectors_dir, snapshot_file)` -> `InferCatalog` (offline).
- `plan_migration(findings, catalog)` -> `MigrationPlan`: per entry `draft`/`duplicate`/
  `device_capability`/`superseded`/`unsupported`/`rejected`, `drafts`, `offered`,
  `local_mcps`, `removals(client)`, `kept(client)`, `vault_secrets()` (`SecretStr` only),
  `public()` (no values). Windows `cmd /c` is stripped first (`unwrap.py`).
- `upload.migrate_and_register(state, ui, plan=, findings=, ctx=)`: secrets -> vault,
  drafts with `secret_refs`, device registration with scanned facts; resumable through
  `ledger.Ledger` (`~/.selfmcp/migration.json`, refs only, owner-only).

Rules: a draft never holds a value; duplicates merge only when they add no secret;
project entries are never removed; the state never holds a secret.

Test: `uv run pytest packages/installer/tests/migrate -q` (both synthetic homes).
