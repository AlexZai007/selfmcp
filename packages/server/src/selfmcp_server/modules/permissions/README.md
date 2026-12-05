# modules/permissions (ADR 0096)

Purpose: owner-configurable approvals. Which actions the owner's AI may do directly
("allow") and which still go through an approval link or a draft ("ask").

Interface:
- `Permissions` (slot `permissions`): `get() -> Policy`, `set(policy)`,
  `allowed(principal, key)`, `effect_allowed(principal, effect, upstream_id)`.
- Keys: `vault.reveal`, `vault.add`, `vault.write`, `mcp.add`, `mcp.remove`, `mcp.update`,
  `mcp.restart`, `notes.delete`, `tools.send`, `tools.write`, `tools.tainted`.
- Presets `full` (default, also when the file is missing), `balanced` (the behaviour
  before ADR 0096; fakes mode uses it), `strict`;
  per-key overrides; per-MCP overrides for `write` / `send`. `lowers(old, new)` lists what
  a change makes less protected: the panel asks for a passkey or code for those.
- Storage: `<data_dir>/panel/permissions.json` (0600); memory with fakes.
- Floors: guests never; every call still logged; values still scrubbed; vault reveal
  still needs an unlocked vault (vaultd `reveal_open`, ADR 0096).

Test: `uv run pytest packages/server/tests/permissions -q`.
