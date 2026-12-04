# 0072 — Setup API review fixes: a single-use setup, per-act owner approval

Date: 2026-12-04. Status: accepted; integrated by [ADR 0068](0068-m5-finish-integration.md). Amends
[ADR 0071](0071-ws-setup-api.md) #1, #3, #4, #5 and its "Why"; touches ARCH §13.10.
Deviates from ARCH §7.1 / ADR 0004 #3 as recorded in decision 3 below.

## Context
A review of WS-SetupAPI found: the setup token stayed valid for 2 h after the owner
setup was finished; with that token alone `POST /setup/api/backup` could replace or
switch off the backup target and returned the existing restic password (which
`/backup/password` gives only after the owner password); one installer sign-in let the
caller register any number of devices and mint any number of full tokens for an hour;
`totp` showed the authenticator secret of an owner made another way; the anonymous
`/session` body was read whole before the size check; drafts let unlabelled
high-entropy values through; a re-upload overwrote a skill file the owner had edited.

## Decisions
1. **The owner setup is open once.** It is open while the owner was made by this API
   (`owner_via_setup` in `state.json`) and the authenticator, statistics and backup
   steps are not all done. An owner made another way (admin CLI) counts as having its
   authenticator done. The step that finishes the setup uses the current token up
   (`SetupTokens.spend`). Once closed, `owner`, `passkey-link`, `totp`, `totp/confirm`,
   `statistics` and `backup` answer 409 to any token; `status` and the calls that also
   check the owner password (`backup/password`, `totp/recovery-codes`,
   `recovery/rotate`) keep working with a newly issued token, which the recovery-kit
   phase fetches on the 401 the same way it did on expiry.
2. **Each owner-setup choice is made once.** `statistics` accepts the same value again (a
   retry) and refuses another; `backup` refuses any call once a target (or "none") is
   stored, and only ever returns a restic password it has just created. The installer
   keeps a choice the server already holds (from `status`) instead of posting it again.
3. **Owner approval is per act, not a time window.** Each sign-in carries one approval
   for each act one install needs: register one computer, issue one `helper`, one
   `verify` and one `local_client` token per AI client (at most 6 tokens). An act spends
   its approval when it succeeds (a refused act gives it back); a second act of the same
   kind answers 401 `reauth`, so the wizard asks for the password and a new code. The
   1 h limit stays, and approvals are not honoured from another client address than the
   one that signed in (other calls still work there; the change is logged).
   *Deviation:* ARCH §7.1 gates device registration with the `ApprovalService` factor
   (single use, 60 s, bound to action and target) and ADR 0004 #3 asks for a factor per
   new device or token. The installer cannot run that ceremony yet: passkeys are not
   registered from the local wizard (ADR 0071 #8) and the approval pages live on the
   server's origin. A sign-in with a fresh TOTP code that approves a fixed, small set of
   acts is the closest bar available now; moving the installer's acts onto
   `ApprovalService` challenges is open work for when passkey registration lands.
4. **Sessions end.** `DELETE /setup/api/session` signs out; the daemon signs out every
   session of the run when the install is DONE.
5. **Bodies are capped while they are read** (Content-Length checked first, then a
   running count), and Caddy refuses bodies over 80 MB on `/setup/api/*`.
6. **Drafts.** Inside `env`, `headers`, `http_headers`, `args` and `arguments`, any
   high-entropy value (except a labelled digest: `sha256:…`, `sha512-…`, `…@sha256:<hex>`)
   and any plain value under a secret-looking name is refused unless it names a slot.
7. **Skills are never overwritten under the owner.** Upload records keep the SHA-256
   written; a skill file is replaced only when it is still exactly what this installer
   wrote, otherwise the new copy goes to notes `imported/` (git history) and the owner's
   file stays.

## Why
ADR 0071 said a buggy or compromised installer cannot mint device tokens without a
fresh code; with a 1 h window that held only for the first act. Now every extra device
or token kind needs a new code, a leaked setup token is worthless once the owner setup
is done, and a leaked token during setup cannot touch backups that are already set.

## Tests
`packages/server/tests/setup_api`: token used up after setup and refused 90 min later
(except status and password calls), backup never replaced or read with the token alone,
TOTP secret hidden for an owner made by the CLI, one approval per act (6 tokens, then
`reauth`), address change and sign-out, body cap (Content-Length and streamed),
draft refusals and allowed digests, edited skill kept.
