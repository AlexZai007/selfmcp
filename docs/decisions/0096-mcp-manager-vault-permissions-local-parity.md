# 0096 — MCP manager, vault screen, owner permissions (Full access default), local parity

Date: 2026-12-05. Status: accepted. Touches REQUIREMENTS (principle #1, hard requirement 4),
ARCH §4.10, §6.4, §7.1; packages `core` (approvals actions, vault contract, infer,
migration 0012), `vaultd` (`reveal_open`, trash restore, merged updates), `server`
(permissions module, connectors registry/review/front/pkgmeta, gateway dispatch, vault
module, notes provider, approvals subjects, mcp_front, panel).

## Context
The owner tested the live test server and found: no way to remove an MCP from the panel
or from his AI; a removed connector blocked a fresh install ("already installed with a
different manifest"); two confusing screens (Connect, Services); no vault screen; approval
links for almost every action; pasted client configs that lost their token or header,
could not reach their own API (egress `none`), were refused without a version, or ended in
"Installing failed" with no reason. A Telegram MCP moved by his AI needed copying a header
by hand and rejecting an empty draft.

Owner decisions (2026-12-05):
- **Principle #1**: using AI through `self` must feel like no difference from local MCPs,
  or like magic. When safety and simplicity conflict, the simple default wins and the safe
  option is a setting. No dead ends; every error says what to do next.
- **Approvals are owner-configurable, default Full access** for the owner's AI.

## Decision
1. **Permissions** (`modules/permissions`, slot `permissions`, file
   `<data>/panel/permissions.json`, 0600). Keys `vault.reveal`, `vault.add`, `vault.write`,
   `mcp.add`, `mcp.remove`, `mcp.update`, `mcp.restart`, `notes.delete`, `tools.send`,
   `tools.write`, `tools.tainted`; presets `full` (default, also for a missing file),
   `balanced` (the rules before this ADR; fakes mode uses it so other suites keep testing
   the approval flows), `strict`; per-key and per-MCP (`write`/`send`) overrides.
   "allow" = the AI does it directly; "ask" = the existing approval flow. Consulted
   server-side by the dispatcher (sends direct vs draft, writes of non-builtin MCPs, taint
   hold), the vault tools, `connect`, `notes_delete`. Floors: guests never; every call is
   logged; values scrubbed; reveal only while unlocked; a change that lowers protection
   (`lowers(old, new)`) needs a passkey or code (`permissions.lower`), raising does not.
   Destructive tools are classed `write` (annotations raise effects), so "irreversible"
   tools follow `tools.write`.
2. **vaultd `reveal_open`** (column `vault_meta.reveal_open`, migration 0012, default
   true): `decrypt_for_reveal`/`totp_code` take `approval?`; without one they answer only
   while `reveal_open` is on, and personal items still need an unlocked vault. Turning it
   on needs the vault password or a `vault.policy` approval for `REVEAL_TARGET` (vaultd
   verifies); off is free. The app's `vault.reveal` permission and vaultd's flag must both
   allow; otherwise `vault_reveal` falls back to the approve link.
3. **Vault**: `restore_item`, `list_meta(trashed=True)` (trash is a timestamp, never an
   erase), `update_item(merge, remove_fields)`. New tools `vault_update` (merge fields,
   remove fields, rename, tags) and `vault_delete` (to the trash); under "ask" they file an
   owner request (`/i/a_…`, `vault.edit` / `vault.delete`) whose values are held in memory
   behind `Hidden` and never shown. `RequestSubject` now also takes tool-filed requests:
   handlers check ids against core data and show model text only as values.
4. **MCP lifecycle**: `registry.remove` from the panel (confirm `connector.remove`) and
   from the AI (`connect(action="remove")`; under "ask" an owner request). A connector
   whose instances are all removed is replaced by a new install, and a removed instance
   comes back under its own name (same id; history and audit stay). `stop` (state
   `stopped`), `restart`, `set_network` (none / public / allow+hosts), `add_env_secret`
   (new env slot; the value goes to the vault via `bind_input`), each audited and
   restarting the MCP; the AI gets the same through `connect(action=restart|update|
   set_network|set_secret)` under `mcp.*`. Re-pasting an installed connector with a
   different manifest raises `ManifestChanged` with a diff (version, secrets, network,
   config); the review page shows it and "Update" runs `registry.replace` (in place,
   every live instance reinstalled, bound slots kept).
5. **Local parity (paste = client config)**: `KEY=v npx pkg`, Claude Code / Desktop JSON
   entries, OpenCode (`mcp` key, `command` list, `environment`), Codex TOML, and
   `claude mcp add [-t http] name URL -H "K: V" -e K=V [-- cmd]` all infer the same
   draft; env values and header values (name and scheme kept) go to the vault bound to the
   MCP; an entry's own name becomes the connector id. Pasted npm/PyPI packages get egress
   `public` (HTTPS to public hosts; private ranges and the server's own services stay
   blocked by the egress proxy). A package without a version is pinned at install from the
   registry (`pkgmeta.RegistryLookup`: npm `dist-tags.latest`, PyPI `info.version`); env
   names in its README matching `*_TOKEN|_API_KEY|_KEY|_SECRET|_PAT` become optional
   slots. Under `mcp.add` = allow, the AI's `connect` with the values in hand installs at
   once (`keep_values`: the model channel keeps secrets for the vault instead of dropping
   them) and answers "installed" or a plain error; a newer draft for the same connector
   supersedes older pending ones. The `connect` description and the instructions tell the
   AI to pass the whole config entry in one call.
6. **Panel**: one nav item "MCP" (cards; detail page with links, pin, run mode, network,
   secrets, tools, 30-day usage chart, errors, Restart/Stop/Update/Remove, network and
   secret forms; "Add MCP" with catalog search and paste; local-only MCPs per device),
   "Vault" (lock state, unlock, search, add, edit/show behind a factor, copy, delete to the
   trash, restore) and "Permissions". Old `/panel/connect` and `/panel/setup` redirect.
   Failure reasons reach the page as data (`Panel.problem`), never only "failed".

## Why
- The owner's decision: friction is the main risk to the product; the safe options stay
  one click away as settings, and the floors keep the hard guarantees (guests, logging,
  scrubbing, locked vault, factor to lower protection).
- `reveal_open` lives in vaultd so the app alone still cannot read a personal value the
  owner set to "ask".
- Reusing `RequestSubject`, the confirm page and the registry keeps one approval path.

## Tests
`tests/permissions/test_permissions.py`, `tests/connectors/test_local_parity.py`,
`tests/connectors/test_registry.py` (reinstall, stop/restart, replace, network, env
secret), vaultd `test_reveal_open_trash.py`, panel `test_mcp_vault_permissions.py`,
updated contract/vault tests.
