# vaultd

Purpose: the vault daemon — the only process that holds vault keys. Own container, Unix
socket, peer role from `SO_PEERCRED` (`app | worker | orchestrator`); every rule is
enforced here, not in callers (ARCH §6, ADR 0040, ADR 0046).

Interface:
- Contract `selfmcp_core.contracts.vault`; wire format and rules `docs/schemas/vaultd-rpc.md`.
- `selfmcp-vaultd` runs the daemon, `healthcheck` probes it, `db-role` moves the `vault_*`
  tables to vaultd's own Postgres role (the DB owner in `ADMIN_ROLES` is reported apart, ADR 0070). Env `SELFMCP_VAULTD_`: `DATABASE_URL`, `PEERS`
  (`app=10001,worker=10002,orchestrator=0`), `SOCKET`, `SERVER_KEY_FILE`, `ORIGINS`, `ADMIN_ROLES`.
- `client.VaultdClient` implements `VaultClient` plus blob streaming (1 MiB chunks); the
  app wraps it in `VaultSecrets`. `engine.Engine` holds the rules, `store.PgStore` the rows.
- Methods: `status init unlock lock touch set_policy change_password rotate_recovery` · `passkey_pin
  passkey_unpin passkey_list prf_enroll totp_set approval_challenge approval_verify` ·
  `list_meta add_item update_item trash_item restore_item decrypt_for_reveal totp_code blob_put blob_get`
  · `declare_slots bind_slot set_slot resolve_slots resolve_bound write_output unbind` · `seal unseal` · `wrap_server_key unwrap_server_key` (backups, ADR 0078).
- Keys (`crypto.py`): password → Argon2id (256 MiB) → KEK → VK; also VK under a passkey-PRF
  key and under the 24-word recovery phrase. `server.key` → SK for the `service` class
  (connector slots, secret outputs, `seal`/`unseal`): works while locked and after restart.
- Relock: 7 d without `touch`, 30 d absolute (ADR 0002); longer needs password or a
  `vault.policy` approval (ADR 0051); `lock` now, always locked after a restart. Keys are `mlock`ed and zeroed; no core dumps; no swap (compose: 320 MiB).
- Approvals (`factors.py`): the raw WebAuthn assertion or TOTP code over a nonce vaultd
  issued, verified against the factors it pinned, once. Changing a factor (`passkey_*`,
  `prf_enroll`, `totp_set`) or binding a personal item needs the password or an approval.
- Slots: values core stores go only into items vaultd created for that (instance, slot);
  an owner item is never bound to an output slot (ADR 0020 #19). Bindings live in the item.
- `testing.py`: `SoftPasskey`, `running_vaultd`. Deploy (ADR 0049): `compose.{vaultd,peers}.yaml`.

Test: `make test-vault` (unit + container bed); the running stack: `make vault-stack-e2e`.
