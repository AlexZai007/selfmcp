# clients/ (WS-Migrate)

Purpose: phase 10, rewrite Claude Code, Claude Desktop/claude.ai, Cursor, Codex and OpenCode
so only
`self` and local-only entries remain, in the order add `self` -> login -> verify a real
`status` call -> remove migrated entries (ARCH §13.8, ADR 0065); `rollback-clients`.

Interface:
- `configs`: `config_files`, `read_entries`, `entry_findings` (one reader for all clients),
  `edit` (atomic, refuses concurrent writes), `add_self_json`/`add_self_toml`,
  `remove_entries` (never removes `self`).
- `instructions`: "Make SelfMCP your AI's memory" (ADR 0108): back up CLAUDE.md / AGENTS.md,
  write one marked block; `restore_all` runs in `rollback-clients`.
- `rewrite.rewrite_all(state, ui, ClientsContext)` and `phase.ClientsPhase` (also offers
  the device helper); `complete(state, plan)`.
- `backup`: redacted backups in `~/.selfmcp/backups/<ts>/` (`«moved to vault:<k>»`) and
  full copies beside them (`*.full.json`, `*.orig`, owner-only, ADR 0103).
- `rollback.rollback_clients(state, hub=, owner=, runner=, probe=)`.
- `system`: `CommandRunner`, `ProcessProbe` (psutil), `atomic_write`, `private_dir`,
  `write_private_file` (chmod or `icacls`, OS passed in so Windows runs in tests).

Rules: Claude Code only through `claude mcp add/remove` unless the CLI is absent and the
client is closed; entries leave a client only after it is verified on this device and
their values are on the server; an older `self` is replaced only on the owner's answer; Claude Desktop is
skipped in Local mode; rollback can be run again until every entry is back (ADR 0066).

Test: `uv run pytest packages/installer/tests/clients -q`.
