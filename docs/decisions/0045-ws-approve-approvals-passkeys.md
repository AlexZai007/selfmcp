# 0045 — WS-Approve: passkeys, the approve page, approval subjects, new-network alert

Date: 2026-12-03. Status: accepted (done locally; wired by the integrator).
Implements PLAN M3 "`auth/passkeys.py`, `approvals`" and IMP-9. Builds on ADR 0040
(contracts), reads ADR 0002, 0020, 0021, 0039. Touches ARCH §5.4, §5.6, §6.3, §7.1.

## Context
ADR 0040 fixed the contract (`challenge` -> `verify` -> `consume`). This workstream builds
the real service, the passkey ceremonies, the page `/i/<id>` and the adapters that let one
factor gate drafts, connector installs, update proposals, egress widenings, notify-sink
enabling and device registration.

## Decisions
1. **One page, many subjects.** `/i/<id>` resolves the id through a `SubjectRegistry`. A
   subject returns the exact `(action, target)` the challenge is bound to and, after
   verification, acts through the owning module's public API. Built in: outbox draft,
   connector review draft (`connector.install`), update proposal `u_<uuid>`, owner
   requests `a_...`. Other modules add subjects; none of them edits this module.
2. **An update that changes egress is approved as `egress.widen`.** There is no separate
   "widen" record: egress changes arrive as update proposals (ADR 0027). The action is
   chosen from the stored diff, so the assertion is bound to the widening and the page
   shows both host lists.
3. **Owner requests live in process memory for 15 minutes** (`notify.enable`,
   `device.register`): one app worker in alpha (ARCH §5.7), no table in migration 0005.
   Only trusted code creates them; a model cannot mint an `a_...` link. The panel may
   instead call `challenge`/`verify`/`consume` inline; both paths end in the same factor.
4. **Reject needs the factor too** (`Approval.from_token(token, approve=False)`), so the
   page has no state-changing request that works without a proof.
5. **Who consumes.** The outbox consumes a draft token itself, right before sending; the
   draft subject hands it over unconsumed and burns it afterwards if it is still live.
   For modules that know nothing about tokens (review, registry, notify, devices) the
   subject consumes and then calls them.
6. **CSRF on `/i/*`**: `Origin` = own origin and `Sec-Fetch-Site: same-origin` (checked in
   the handler and by `OriginGuardMiddleware` for `/i`), plus a server-key-signed token
   bound to a page cookie and to the challenge id. The cookie is `__Host-` on https. The
   page has a strict CSP with a per-response script nonce; template values never enter the
   script, they travel in an escaped JSON block.
7. **No password on `/i/*`**, including `/i/login` (passkey sign-in). The password + code
   form stays in the panel, which is never linked from a model-written message.
8. **Passkey ceremonies are stateless and single use.** Registration and sign-in carry the
   challenge in a signed blob (5 min) and spent challenges are remembered in the process,
   because synced passkeys keep their signature counter at 0 and a counter alone would not
   stop a replay. A sign-in challenge is claimed before verification starts (parallel
   posts of one assertion give one session). The counter still moves by compare-and-set for authenticators that count.
9. **Pinning.** `Passkeys.add` pins a key in vaultd before it stores the row; a refused
   pin stores nothing. With a vault client, `Approvals.verify` also asks vaultd
   (`approval_verify`): a row added to the `passkey` table behind the app's back approves
   nothing. vaultd unreachable = approval refused (fail closed); a vault that was never
   initialized has no pins, so the app's table decides.
10. **PRF.** One random salt per passkey (`passkey.prf_salt`), requested with
    `evalByCredential`. The 32-byte output goes only to vaultd (`prf_enroll`, `unlock`) and
    is registered with the scrubber. Sign-in unlocks a locked vault in the same tap, or
    enrolls the passkey when the vault is open; vault trouble never fails a sign-in.
11. **TOTP limits.** Five wrong proofs lock a challenge (ADR 0040); wrong codes are also
    counted across challenges (lockout 60 s doubling to 15 min), since every page load
    opens a new challenge. For vault actions the code is pre-checked without claiming the
    time step: vaultd claims it.
12. **IMP-9 without GeoIP.** Every accepted bearer token reports `(connection, address)`;
    the address is reduced to /24 or /48 and never stored in full. The first network of a
    connection is its baseline; each later new prefix is recorded with `alerted_at` and
    raised once. `connection_network` is the durable alert list; an Inbox notice
    (`auth.new_network`) is added when an Inbox is wired. A failing watch never fails a
    request.
13. **`PanelSessions` is implemented here** (`sessions.py`, table `panel_session`): the
    passkey sign-in needs it and no other workstream owns the table.

## Changes after the independent review (2026-12-03)
14. **Attempts are reserved, not counted afterwards.** `verify` takes one of the five
    attempts of a challenge with a compare-and-set in the store (`attempt`) before any
    proof is checked, and gives it back unless the proof was wrong. TOTP checks run one
    at a time per process: lockout read, code check and failure record are one step, and
    a code is never checked for a challenge that was decided meanwhile. N parallel
    guesses are at most five checks, on one challenge or on N. The cross-challenge
    lockout is global by design: guessing codes can lock the TOTP fallback for up to
    15 minutes, never the passkey.
15. **Rate-limit keys are networks**: the IPv4 address, or the /64 of an IPv6 address.
16. **Egress is `(mode, hosts)`** of the real `Network` model. A proposal is
    `egress.widen` when the mode rises (`none` < `allow` < `public`), a host is added
    under `allow` (text comparison, no CIDR arithmetic; `{config.x}` is a host), or a
    mode is unknown. The page lists the new hosts first, then access now and after. The
    install page shows the host list as well.
17. **Drafts are shown per argument**, recipients first (`to`, `cc`, `chat`, ...), then
    by length; each value is clipped on its own and says how much is hidden. The subject
    reads `preview["fields"]` (name -> value) and falls back to `preview["args"]`. When
    the outbox stored only the beginning of the JSON, the complete arguments are
    recovered and the page warns that the preview is incomplete. Showing the recipient
    of a long message for certain needs the outbox to store `fields` (WS-Gateway).
18. **A passkey sign-in asks vaultd too.** A key vaultd never pinned is refused; when
    vaultd does not answer, the sign-in works (#10) but the session starts without the
    `fresh` window. Membership in the pin list is checked, not the public key: whoever
    can rewrite the `passkey` table can write `panel_session` too, so the guarantee
    stays where it was, in `approval_verify` behind every dangerous action.
19. **Owner requests are claimed before the first await** (`deciding`): two tabs with two
    verified challenges run the handler once.
20. **Vault actions are passkey-only for now.** vaultd checks a code against its own
    TOTP secret and nothing gives it one yet (`totp_set`); copying the app's secret
    there on its own would let whoever rewrites the app's secret choose vaultd's.
    `SELFMCP_APPROVALS_VAULT_TOTP=1` offers the code once WS-Vault sets the secret.
21. **IMP-9 past 200 networks.** The table stops growing; an unknown network past the cap
    still raises an alert, at most one per hour per connection. The watch calls the
    notify service with kind `auth.new_network` once that kind exists in
    `connectors.notify.model` (one line at integration); a failing sink loses no alert.

## Why
The approve page is the one place a prompt-injected model can lead the owner to. Keeping
every action behind the same verified proof, bound to the exact target by the challenge,
means the model can open the page and press anything it likes and still approve nothing.

## Tests
`packages/server/tests/approvals` (memory + Postgres, Chromium virtual authenticator) and
`tests/integration/approvals` (`-m "m3 and approvals"`: real outbox and dispatcher on
Postgres, approvals in Chromium, press-without-proof, cross-site POST to `/i/*`, `/c/*`).

## Not done here (needs the integrator or another workstream)
The notification kind `auth.new_network` in `connectors.notify.model` (title written by
core); `fields` in the outbox preview (#17); `totp_set` at vault init and on TOTP change
(#20); a CI step with Chromium; approval requests that survive a restart.
