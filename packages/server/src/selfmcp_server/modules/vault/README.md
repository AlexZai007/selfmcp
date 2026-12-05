# modules/vault (WS-Vault, M3)

Purpose: the app's side of vaultd (ARCH §6) — the socket client, the builtin `vault_*`
tools and the reveal flow. No key and no policy lives here: vaultd decides everything.

Interface:
- `register(ctx)` → `get(ctx)` returns `VaultModule`: `client` (`VaultClient`, real
  `selfmcp_vaultd.client.VaultdClient` or `FakeVault` with fakes), `secrets`
  (`VaultSecrets` = `SecretResolver` + `SecretSink`), `service`, `provider`, `subject`,
  `awake` (`KeepAwake`: which connection last kept the vault awake, shown on Home).
- Tools (namespace `vault`, owner only): `vault_list(query?, type?)` (metadata, never
  values), `vault_add(title, type, fields, tags?, use_with?)` (class `personal`; values to the
  scrubber first; `use_with` binds the new item to services for `$secret` tool arguments,
  vaultd `resolve_bound`, ADR 0093), `vault_reveal(item, field, request_id?)`, `vault_totp`,
  `vault_update`, `vault_delete` (trash; ADR 0096).
- Permissions (ADR 0096): with `vault.reveal` allowed and vaultd `reveal_open` on, reveal
  answers at once; otherwise the reveal flow: first call files a request `r_…` and returns
  `status: pending_approval` + `approve_url` (`<public_url>/i/r_…`); the approve page loads
  it through `RevealSubject` (`modules.approvals.subjects.Subject`) and hands the verified
  token to `decide`; vaultd re-verifies the proof and decrypts; the value waits 2 min for
  the same connection and is returned once on the second call (`request_id`).
  A field named like a blob id (`b_…`) returns the document as an image block.
- Locked vault → error `vault_locked` with "open your SelfMCP panel and unlock" (never a
  link, ARCH §6.3). vaultd down → `vault_unavailable`. Guests → `forbidden`.
- Settings (`SELFMCP_VAULT_`): `ENABLED` (auto|on|off; auto = socket exists or fakes),
  `SOCKET`, `ROLE` (app|worker|orchestrator), `TIMEOUT_S`, `REQUEST_TTL_S`, `PICKUP_TTL_S`,
  `MAX_PENDING`, `MAX_IMAGE_BYTES`. Requests live in this process (a restart drops them).
- `migrate.import_connector_secrets(client, instances)`: M2a connector secrets → vaultd
  `service` items (works while locked; refs become slot names; ADR 0046).

Test: `uv run pytest packages/server/tests/vault -q` (uses `FakeVault` and, for one test,
the real daemon on a temporary socket).
