# 0051 — WS-Carry (M4): M3 final-review minors — approve page arguments, vault policy proof, vault activity, worker uid

Date: 2026-12-03. Status: accepted (done locally). Closes four minors of the M3 final
review and two open items of the PLAN M3 rows. Touches ARCH §6.3, §6.4, §7.1. Reads
ADR 0003, 0004, 0020, 0041, 0045, 0046, 0047, 0048, 0049.

## Context
The M3 final review left four minors: (1) on `/i/<id>` a draft argument named `Tool` or
`Effect` was drawn as a row just like the server's own rows; (2) in the vaultd overlay the
worker runs as uid 10002 and cannot use the app's files; (3) `set_policy` let the `app`
role make the relock timer or the absolute lifetime longer without the owner's proof;
(4) the dispatcher touched the vault before it knew the call was a real, permitted tool
call. Also open: the approve page clipped each argument at 400 characters, approval
requests and vaultd blob grants do not survive a restart.

## Decisions
1. **Model-written arguments are drawn apart.** `Pending` gains `args` (`ArgRow`: name,
   clipped value, whole value) and `args_note`. The page draws core rows (`Tool`,
   `Effect`, ...) first, then a heading "Written by the assistant" and the arguments, each
   name with the fixed prefix `arg: ` on one line (line breaks folded). A name equal to a
   core label (`CORE_LABELS`) also gets "(written by the assistant)". The "N more
   arguments not shown" line, which lists model-written names, moved into that section.
   `draft_rows` now returns `(core rows, argument rows, note, cut)`.
2. **No more hard 400-character clip.** A value longer than 400 characters shows its first
   400 and a `<details>` "Show all N characters" with the whole value (up to 20,000, more
   than the outbox stores); no script, so the page CSP is unchanged. All expanders of one
   page share 40,000 characters; an argument over what is left keeps only its preview and
   the page shows the "incomplete" warning. Who-first ordering
   stays as it was (ADR 0041).
3. **`vault.policy` is a vault-verified approval action.** Added to `ApprovalAction` and
   `VAULT_VERIFIED_ACTIONS`. `set_policy` takes `approval?` (RPC schema, client, protocol,
   `FakeVault`). `policy_widens` decides: a longer inactivity timer, a longer lifetime, or
   a lifetime switched off. A widening needs the vault password or an approval for
   `policy_target(relock, lifetime)` (`vault-policy:<relock|->:<lifetime|->`), verified
   and consumed by vaultd against the factors it pinned; switching the lifetime off still
   needs the password only. Shorter values need nothing. The panel's settings form asks for
   a passkey through the confirm page (`consume=False`: vaultd consumes it) or takes the
   vault password typed on the same form when no passkey is at hand; a wrong password is
   "Wrong vault password". The app's TOTP is not a vaultd factor (`totp_set` still has no
   caller, ADR 0049), so a code alone cannot widen the policy.
4. **Vault activity is counted after resolution and the scope checks.** The dispatcher
   touches only for an owner call that resolved to an active tool, is visible to the
   connection, and passed `vault:use` and the slot check. A guessed name, a held tool or a
   refused scope keeps nothing awake. The touch also comes after the draft branches: a send,
   or a call that taint turned into a draft, did not run and uses no secret, so a
   connection that only drafts does not keep the vault unlocked. The hook now takes the principal; the vault module
   keeps `KeepAwake` (per connection: label, last time, at most 32, memory of this web
   process) and Home lists the last five under the vault card. A restart forgets the list;
   it never extends the timer (vaultd owns it).
5. **Worker uid 10002 in the overlay: known limit, documented and checked.** The app runs
   as `10001` with its image group (gid 999), creates `/data` dirs 0755 and `server.key`
   0600. So the overlay's worker (`10002:10001`) cannot read `server.key` or `vapid.bin`
   (its web push is off) and cannot write `/data`. Today the worker runs only the pin
   recompute, which needs neither. `make vault-stack-e2e` now defers that job through
   Postgres and requires `succeeded`, and asserts the limit as it is, so a fix makes the
   check fail and this ADR gets updated. The fix is M5 installer work together with the
   worker's uid: one shared data group for app and worker, `server.key` 0640, app umask
   0007 (shared files, not this workstream's).
6. **Restart survival: not done.** Owner requests (`/i/a_…`) would need a table (a new
   migration). vaultd blob grants are moot: vaultd always comes back locked after a
   restart and reading a personal blob needs it unlocked, so the owner approves again.

## Not done, and why
- Requests surviving a restart: needs migration work outside this workstream.
- The worker's file access in the overlay (decision 5): installer + shared app code (M5).
- A real browser run of the expander and the new settings field: covered by HTML tests
  only; the Chromium m3 suite is unchanged.

## Results (dev Mac, 2026-12-03)
See the WS-Carry report: unit tests for the page, the dispatcher, the panel, vaultd and
the fake/daemon parity transcript (incl. the new policy steps), `make vault-stack-e2e`
7 passed with the app image under a separate tag.
