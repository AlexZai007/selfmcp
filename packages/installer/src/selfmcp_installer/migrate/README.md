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
- `placement`: "keep on this computer / move to the server" form (`upload.placement`,
  default + reason per entry, ADR 0085), choices in `~/.selfmcp/placement.json`,
  `plan_migration(..., placement=)`; `local_entries` (kept tools, no values).
- `upload.migrate_and_register(state, ui, plan=, findings=, ctx=)`: each moving entry
  through the server's connect path (`connect_plan`, ADR 0103; old servers: drafts via
  `push_plan`), device registration with scanned facts; resumable through
  `ledger.Ledger` (`~/.selfmcp/migration.json`: refs and connect answers, no values);
  `plan.keeping(ledger.not_moved())` keeps what the server did not take in the client.

Rules: a value goes only to the owner's server over HTTPS; a draft never holds a value; duplicates merge only when they add no secret;
project entries are never removed; the state never holds a secret.

Test: `uv run pytest packages/installer/tests/migrate -q` (both synthetic homes).
