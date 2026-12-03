# 0046 — WS-Vault: the vault daemon, its key hierarchy and the `vault_*` tools

Date: 2026-12-03. Status: accepted, amended by ADR 0048 (#4, #5, #6, #8) (done locally, not wired into `DEFAULT_MODULES` or
`deploy/compose.yaml`). Implements PLAN M3 "`packages/vaultd`, `modules/vault`". Builds on
ADR 0040 (RPC contract), reads ADR 0002, 0020, 0021, 0039. Touches ARCH §6.

## Context
ADR 0040 fixed the RPC table and the client protocol. This workstream builds the daemon
behind it, the client, the app-side module, and proves the PLAN acceptance items that
belong to the vault: roles by peer uid, reveals only with a valid assertion, relock by
time, service connectors running while locked, memory limits.

## Decisions
1. **One engine, one thread.** `Engine` is synchronous and transport-free; the socket
   server runs every call on a single worker thread. KDF runs (256 MiB each) and decrypts
   are serialized by construction, so the 320 MiB limit holds without a semaphore.
   Check order for every call: role -> parameter names -> relock clock -> `needs` -> method.
2. **Keys.** `VK` (random) is wrapped three ways: password -> Argon2id (m = 256 MiB, t = 3)
   -> KEK; passkey PRF output -> HKDF -> KEK per credential; 24-word recovery phrase ->
   HKDF -> RK. `server.key` (file, 0600, in a volume only vaultd mounts) wraps `SK`, the
   `service` class key. Every item has its own key, wrapped by `VK` (`personal`) or by a
   key derived from `SK` (`service`). AES-256-GCM everywhere; the AAD of an item binds id,
   version, class, `core_created` and origin, so a row edited in Postgres does not decrypt.
   A weaker KDF is refused unless `SELFMCP_ENV=test`.
3. **Owner factors are sealed under `SK`, not `VK`** (`vault_meta.passkey_pin`,
   `totp_sealed`): approvals verify while the personal class is locked. If the sealed blob
   does not open, no factor verifies until the owner pins again with the password.
4. **Verify, then commit.** An approval is verified first (challenge recomputed, action and
   target of this very call, WebAuthn assertion with user verification against the pinned
   key, or TOTP) and burned only when the guarded operation is certain to run; a refused
   call never costs the owner an approval. Burned challenge digests (last 1000), sign
   counters and used TOTP steps are persisted with the pins. Wrong TOTP codes are counted
   across challenges: 5 lock the method for 15 min, doubling up to a day.
5. **`approval_verify` is verify-only.** It serves the app for actions the app is the
   authority for; it burns nothing. For `vault.reveal`, `vault.totp`, `passkey.add` the
   guarded method itself verifies and burns.
6. **Relock.** The rule is applied before every call and by a 30 s timer, so keys are
   zeroed even when nobody calls. `touch` is the only activity; its timestamp is persisted
   at most once a minute. A restart always comes back locked (`restart` when it was open).
7. **Roles.** uid -> role from `SELFMCP_VAULTD_PEERS`; one uid cannot hold two roles; an
   unknown uid is disconnected before a byte is read. vaultd's own uid gets a `health`
   role that may call `status` only (container health check).
8. **Slots.** `set_slot` and `write_output` write only into a `service` item vaultd created
   for exactly that (instance, slot), checked through the authenticated AAD. Such items
   cannot be edited by hand or bound to another instance. Releasing a slot moves a
   core-created item to the trash (a timestamp); nothing is erased.
9. **Documents.** Blobs are 1 MiB chunks under the item key. One `vault.reveal` approval
   (target = item + blob id) opens one in-order read for 60 s.
10. **The hub's own approval code is never a vault item**: a `totp` item whose seed equals
    the pinned TOTP secret, or whose `otpauth://` label names the hub's host, is refused.
11. **Memory hardening is best effort and reported**, not assumed: `RLIMIT_CORE = 0`,
    `PR_SET_DUMPABLE = 0`, key buffers `sodium_mlock`ed and zeroed on lock, compose sets
    `memswap_limit = mem_limit = 320m`, read-only root, no capabilities. Known limit:
    Python copies key bytes for the length of one AEAD call.
12. **Reveal flow in `modules/vault`.** A tool call never decrypts. `vault_reveal` /
    `vault_totp` file a request `r_...` and return `/i/r_...`; the approve page hands the
    token to `RevealSubject`; vaultd verifies and decrypts; the value waits 2 min for the
    same connection and is returned once. Requests live in process memory (one app worker
    in alpha). A locked vault answers with "open your panel", never a link (ARCH §6.3).
13. **M2a secrets.** `modules/vault/migrate.py` declares slots and stores the old values as
    fresh `service` items; refs become slot names. The old file is left in place.

## Why
The app is the component most exposed to model-driven input. With the proof re-verified in
vaultd against keys the app cannot add to, a compromised app can ask but not approve; with
the role taken from the kernel, a compromised worker can read the slots of its connectors
and nothing else.

## Left open
- `deploy/compose.yaml` must give the worker its own uid (it shares the app image and uid
  today); until then both are `app` to vaultd.
- Requests and the 60 s blob grants do not survive an app or daemon restart.
- Vault backups (M6).
