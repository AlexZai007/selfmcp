# 0048 — WS-Vault review fixes: owner proof for factor changes, vaultd-issued challenges, bindings inside items

Date: 2026-12-03. Status: accepted (done locally; callers in WS-Approve and WS-Panel still
to be adapted, see "Left for the integration"). Amends ADR 0046 (#4, #5, #6, #8) and the
RPC table of ADR 0040. Touches ARCH §6.3, §6.4, §7.1.

## Context
An independent review drove the in-memory engine as a compromised app and showed that
vaultd was not yet the boundary ARCH §6.4 claims: the app could set its own approval TOTP
secret, add a PRF wrap of the vault key, remove the owner's passkeys, bind any personal item
to a connector slot and read it back, and replay or stretch an approval whose lifetime only
the app had written down.

## Decisions
1. **Owner proof.** A call that changes what proves the owner, or adds a way to open the
   vault, needs the vault password or an approval verified against the factors **already
   pinned**: `totp_set` (`totp.set`, plus a current code of the new secret), `prf_enroll`
   (`passkey.prf`, signed by that very passkey), `passkey_unpin` (`passkey.remove`),
   `passkey_pin` (as before). With neither: `bad_credentials`. The password is only ever
   typed in the panel; pages reached from model-relayed links stay passkey-only (ARCH §6.3).
2. **`change_password` reports the other wraps** of the vault key (`prf_passkeys`,
   `recovery`) and drops them all with `drop_wraps`; it never keeps them silently.
3. **vaultd issues every approval nonce.** `approval_challenge(action, target)` returns a
   nonce and keeps (nonce → digest, deadline) in memory: 6 min = 5 min to answer + 60 s to
   act. Only an issued, unused, unexpired nonce for exactly that action and target
   verifies; the times inside a token are advisory. A used nonce is forgotten and a restart
   forgets them all, so single use no longer rests on the 1000-entry list of burned digests
   or on signature counters (many passkeys report 0). At most 512 are pending.
4. **`approval_verify` burns the factor use** (nonce, TOTP step, signature counter). The
   app still owns single use of its own token for the actions it is the authority for.
5. **Binding a personal item to a slot is the owner's decision**: `bind_slot` needs the
   password or a `vault.bind` approval for `bind_target(upstream_id, slot, item, field)`.
   `service` items and values core stores itself need none (they are connector secrets).
6. **Bindings live inside the item's ciphertext** (`slots: [[upstream_id, slot, field]]`),
   under the item key. `resolve_slots` answers only when the `vault_slot` row and the
   binding inside the item agree, so a row or a `bound_upstreams` value written by anyone
   but vaultd authorizes nothing. Chosen over an HMAC column: no schema change, and for
   personal items the key is the vault key, not the server key. A binding write bumps the
   item version.
7. **A database role of its own**: `selfmcp-vaultd db-role` makes one role the owner of the
   `vault_*` tables and revokes everyone else; the daemon logs at start who else can read
   them. Defence in depth: a Postgres superuser cannot be shut out by grants.
8. **Policy bounds.** `max_unlock_s` is 0 or 1 h–90 d, validated before anything is saved;
   switching the absolute limit off (0) needs the password.
9. **`touch` is `app` only.** A worker job is not owner activity; `VaultSecrets.touch` is a
   no-op for other roles.
10. **Peers.** `packages/vaultd/compose.peers.yaml` gives the worker uid 10002, pins the app
    to 10001 and mounts the socket into app, worker and orchestrator only; a test reads the
    merged compose configuration and compares it with `SELFMCP_VAULTD_PEERS`.

## Not done, and why
- **The orchestrator stays uid 0.** It needs `docker.sock` (ADR 0032); moving it is not a
  vault decision. The risk named in the review ("root in any peer container becomes
  orchestrator") is void by construction: the orchestrator role may call `status`,
  `list_meta`, `resolve_slots` only, a subset of the worker's and the app's surface, and a
  test pins that subset relation. Root on the host owns `server.key` anyway (ARCH §6.1).

## Known limits
- A personal item released from a slot while the vault is locked keeps a dead binding inside
  it until it is bound or edited again; with a forged `vault_slot` row that one binding,
  which the owner once approved, could be revived. Decision 7 closes it.
- Approvals in flight are lost when vaultd restarts (the owner taps again).

## Left for the integration
- WS-Approve: take the nonce of every challenge from `vault.approval_challenge` (the daemon
  refuses any other); pass `password=` or an approval to `prf_enroll` and `passkey_unpin`.
- WS-Panel: `totp_set(secret, code, password=…)`, `bind_slot(…, password=… | approval=…)`,
  `set_policy(max_unlock_s=0, password=…)`, show `change_password`'s reply.
- Deploy/installer: add `compose.peers.yaml` to the stack (check the worker's writes to
  `/data` under uid 10002), create vaultd's database role and stop running the app as the
  Postgres superuser.
