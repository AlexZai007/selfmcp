# 0049 — M3 integration: one vault client in the app, approvals bound to vaultd, connector secrets in vaultd

Date: 2026-12-03. Status: accepted (done locally). Closes the "left for the integration"
lists of [ADR 0041](0041-ws-gateway-outbox-taint-scopes.md),
[0045](0045-ws-approve-approvals-passkeys.md), [0046](0046-ws-vault-vaultd.md),
[0047](0047-ws-panel-owner-panel.md) and [0048](0048-ws-vault-review-fixes.md).
Touches ARCH §1, §4.11, §5.4, §6.3, §6.4, §7.1.

## Context
The M3 workstreams were built and reviewed apart. Three things did not meet: vaultd now
refuses any approval nonce it did not issue and any new unlock path without the owner's
proof (ADR 0048), while the approvals module still drew its own nonces and enrolled
passkeys for unlock with no proof; the connectors module still kept secrets in the M2a
file; and vaultd had only been run in a test bed, never beside the shipped compose file.

## Decisions
1. **Module order and one client.** `modules.vault` registers before `connectors` and
   fills the `vault` service slot; approvals, outbox, connectors and the panel read that
   one client. Approvals adds the vault's `RevealSubject`, so `/i/r_…` is served by the
   same approve page as drafts.
2. **vaultd issues the nonce of every challenge** when a vault client exists
   (`Approvals._nonce` → `approval_challenge`). vaultd not answering: a vault-verified
   action cannot be challenged at all; any other challenge gets a local nonce and then
   fails closed at the pin check, as before.
3. **One tap signs in and enrols.** vaultd adds a PRF wrap only for a `passkey.prf`
   approval signed by that very key over its own nonce. When the vault is open and a
   PRF-capable pinned key has no wrap, `/i/login` makes the sign-in challenge exactly
   that digest; the nonce and the candidate key ride in the signed sign-in state. The
   signing key is not known in advance, so the candidate is the first key without a wrap;
   any other key just signs in and gets its turn at a later sign-in. Page loads that may
   ask vaultd for a nonce are rate-limited per network (it keeps at most 512 pending).
4. **`Passkeys.revoke` and `enroll_prf` take `password=` or `approval=`** and pass them
   on; a refused unpin revokes nothing in the app table.
5. **Connector secrets live in vaultd** when the vault module is on:
   `connectors/vault_store.py::VaultdSecretStore` has the surface of the M2a
   `FileSecretStore` over the vault client. Every value is a `service` item under the
   server key, so connectors run while the vault is locked or was never created. The
   adapter re-declares an instance's slots from its approved manifest before each write.
   A value pasted on the review screen before the instance exists is a `service` item,
   bound at install. At app start the M2a file is imported once
   (`migrate_file_store`) and renamed `secrets.bin.migrated-to-vaultd`; nothing is
   deleted, and a failed import leaves the file for the next start. Without a vault
   client the file store stays in use.
6. **Owner tool calls are the vault's activity** (ARCH §6.3): the dispatcher calls
   `VaultSecrets.touch` for `owner` principals, at most once a minute per process.
7. **vaultd stays an overlay of the stack**, not a default service:
   `deploy/compose.yaml` + `packages/vaultd/compose.vaultd.yaml` + `compose.peers.yaml`.
   The peers file sets `SELFMCP_VAULT_ENABLED=on` (no guessing from the socket file),
   runs the worker as `10002:10001` (its own uid, the app's group for `/data`) and has no
   `depends_on: vaultd`: the daemon waits for the vault tables, which the app's migration
   creates, so waiting for it would deadlock the first start. `make vault-stack-e2e`
   starts exactly these files and checks from inside the containers that the app is
   `app`, the worker and root in a peer container cannot reveal, unlock or write a slot,
   and a service slot resolves with no unlock. Why not default: the installer does not
   ship the vaultd image, create its database role or know the worker's new uid yet (M5).
8. **`auth.new_network`** is a notification kind; the IMP-9 alert now reaches notify sinks.
9. **CI and `make ci-local`** run `tests/integration -m m3`; CI installs Chromium and
   builds the vaultd image first (never run on GitHub yet, B1).
10. **Pages with a form send `Referrer-Policy: same-origin`**, not `no-referrer`
    (`/i/*`, `/c/*`). With `no-referrer` a browser posts the page's own form with
    `Origin: null`, and the origin check refused the owner's typed authenticator code; a
    Chromium test now types the code into the form. Other origins still get no referrer.
11. **The bridge burst test no longer depends on host speed**: the fixture connector sends
    its 400-event burst with `http.client` (about 1 ms a call) instead of `urllib`
    (about 40 ms under the runner's CPU quota, the same pace as the bridge's refill).
12. **Overlay files are copied byte for byte unless they are text.** The Windows work
    (ADR 0043) gave every file the installer copies LF endings, which also rewrote CR LF
    pairs inside source archives and keystores in the overlay: `make fakevps-e2e` then
    installed connectors from truncated archives. `overlay_bytes` converts only what
    decodes as text and holds no NUL byte.

## Not done, and why
- **No shipped screen creates the vault or registers a passkey.** Both are wizard steps
  (ARCH §13.3, M5). Until then tests drive `VaultClient.init` and `Passkeys` directly,
  and a real install can approve with TOTP only; vault reveals are passkey-only
  (ADR 0045 #18), so they have no owner path yet.
- **vaultd holds no TOTP secret** (`totp_set` has no caller): vault-verified actions stay
  passkey-only.
- **The default stack runs without vaultd** (decision 7): there connector secrets stay in
  the M2a file, the outbox seals with its key file and approvals are verified by the app.
- **Upstream OAuth client** (ADR 0042) is a library with tests; its callback route, the
  "connected as" screen and the calls from the connector lifecycle are not wired.
- vaultd's own Postgres role exists as a command (`selfmcp-vaultd db-role`), not as an
  install step; in the shipped compose the app's role is the database superuser.
