# 0047 — WS-Panel: owner panel, approval step, Web Push sink

Date: 2026-12-03. Status: accepted. PLAN M3 "panel screens ... Web Push notify sink;
strings in `panel/strings/en.toml`". Builds on [ADR 0040](0040-ws-m3-foundation.md);
touches ARCH §1.1, §5.4, §6.3, §7.1, §7.3. Renumbered from 0045 after the independent
review (0045 = approvals, 0046 = vaultd).

## Context
The panel is the one place where the owner sees everything that waits for them and where
most dangerous switches live. It is built against the foundation's contracts and fakes
while the vault daemon, the approve page and the real outbox are written in parallel.

## Decisions
1. **Every dependency is a port and optional.** `PanelDeps` holds the contracts
   (`PanelSessions`, `ApprovalService`, `VaultClient`, `Inbox`, `TaintTracker`,
   `OutboxAdmin`, `DeviceRegistry`), the connectors module, the elicitation relay and four
   small ports of its own (`OwnerLogin`, `Connections`, `ActivitySource`,
   `CatalogSource`). A screen whose backend is missing says so; one failing backend does
   not blank the Inbox. `register(ctx)` fills the ports from the context at registration
   and again at startup, because modules register in any order.
2. **Strings.** One table, `strings/en.toml`; `t()` raises on an unknown key (no silent
   fallback). Templates and `panel.js` hold no wording. Values that come from a
   connector, a client or a model are rendered inside a `data-v` element and are never
   interpolated into a sentence: a connector title cannot pass for panel text, and a test
   renders every screen with a marker table to prove that all visible text is either a
   table string or marked data. A setup error is the panel's sentence followed by the
   driver's text in its own marked box; the review page takes the publisher name from
   the manifest (through `policy.safe_publisher`), not from an English sentence built
   elsewhere.
3. **Request rules (S15).** Every POST needs `Origin` = own origin, `Sec-Fetch-Site:
   same-origin` and a CSRF token derived from the session's secret; the cookie is
   `__Host-`, `HttpOnly`, `Secure` (a plain name only on http for local development).
   CSP is `default-src 'none'` with own scripts and styles only; no inline script, style
   or handler exists. `Referrer-Policy` is `same-origin`, not `no-referrer`: with
   `no-referrer` browsers send `Origin: null` on the panel's own form posts, which the
   origin check must refuse (found by the Chromium test).
4. **The approval step.** `Panel.confirm` parks the action behind
   `ApprovalService.challenge(action, target)` and shows one page: passkey button or
   typed code. The parked action is bound to the session that asked, lives as long as
   the challenge, runs once, and is kept in memory (a restart drops open confirmations,
   nothing else). The panel calls `consume` itself except for drafts, where the outbox is
   the acting module and consumes the token (ADR 0040 #1). A click in a signed-in panel
   therefore never approves, installs or widens anything. The page shows what the one
   approval decides: for an install the source, network access, short name and the two
   review choices; for a draft its preview, boxed as untrusted. A rate-limited challenge
   is a 429 page. When the action fails after the approval was spent, the owner lands on
   the screen they came from with "you confirmed, but the action failed" (no 500, no
   replay); revoke-all goes on past a failing row and reports how many it revoked.
5. **What needs the factor.** Passkey or typed code: draft approval, connector install
   and extra instance, update proposal, enabling a notify sink or its previews, **adding
   a browser as a Web Push destination** (`notify.enable`, target
   `webpush:<sha256(endpoint)[:16]>`: the subscription is validated, parked and stored
   only in the approved action), device registration, a longer vault lock timer or
   unlock lifetime. **Passkey only** (ARCH §5.4, `confirm(require_passkey=True)`): a
   wider scope preset, clearing a session's taint (`connection.widen`, target
   `untaint:<id>`), accepting declared effects (`connector.update`, target
   `effects:<id>`) and revoke-all. On those pages the code form is absent, a posted code
   is refused before `verify` (it is not spent), a token of another method is refused
   after `verify`, and an owner without a passkey is told so (409) instead of being
   offered the fallback. No factor: reject (of a draft, an update, a review draft),
   dismiss, disable, narrow, a shorter lock timer, revoke one, lost device, lock, sign
   out everywhere, remove a push browser. A draft rejected from the panel is recorded
   with `evidence = {via: panel, factor: none, session_login: ...}`; ADR 0045 #4 asks
   for the factor on `/i/<id>` because that page is reachable from a model-relayed link,
   the panel session is not. Vault unlock takes the vault password on Home only.
   Accepting effects as part of a first install stays under the install approval.
6. **Sign-in.** `/panel/login` is the fallback factor (password + authenticator code)
   through the auth service's own limits plus a per-address and a global failure cap.
   Passkey sign-in stays on the approvals module's `/i/login`; both create the same
   `PanelSessions` session.
6a. **GET only reads.** The review page shows the stored draft. Looking at the source
   over the network (probes against hosts named in pasted text) and saving the result
   happens only on the explicit `POST .../check` ("Run checks").
6b. **Vault timers** (ARCH §6.3). Inactivity lock 1 h-90 d and the absolute unlock
   lifetime 1 d-90 d are on Settings. Switching the lifetime off is not offered: vaultd
   wants the vault password for it and the panel asks for that password on Home only.
   After a revoke the connections page offers "Lock the vault" (`connection_revoked`).
7. **Setup** is the generic page of ARCH §4.6 inside the panel session: config form from
   the manifest, then the connector's steps; answers go to the driver once and are never
   echoed. Connector text is boxed as untrusted.
8. **Web Push without a push library** (ADR 0040 "not added on purpose"): RFC 8291
   `aes128gcm` and RFC 8292 VAPID on `cryptography`, sent with `httpx`. The VAPID key is
   sealed with the server key under `<data_dir>/panel/vapid.bin`; subscription keys are
   sealed in `push_subscription`. An endpoint must be https on a browser vendor's push
   host (allow-list, extendable by setting), so the subscribe route cannot make the
   server post to an arbitrary address. A push carries a core title and a link to one of
   our pages; previews are off (no route turns them on yet). 404/410 or five failures in
   a row drop a subscription. `attach()` appends the sink to `NotifyService.core_sinks`
   when that list exists and hooks it behind the notify log sink until then.
9. **HTMX 2.0.4 is vendored** (0BSD, hash in `static/THIRD_PARTY.md`), configured with
   `allowEval: false` and `selfRequestsOnly: true`.

## Why
A panel that only renders is cheap; the risk is the logged-in browser as an attack
surface (another site, an automated browser, connector-written text). The rules above
make each of those fail closed and each is covered by a test.

## Open
- No `ApprovalAction` names vault policy; a longer timer is confirmed as
  `connection.widen` with target `vault-policy:<relock>:<lifetime>`. A `vault.policy`
  action in `contracts/approvals.py` would make the audit line read better.
- Not in this workstream, found by the review: `/i/*` and `/c/*` send
  `Referrer-Policy: no-referrer`, so their plain form posts arrive with `Origin: null`
  and fail the origin check (decision 3 above describes the same trap); the panel is
  not yet in `DEFAULT_MODULES` and `Services` has no M3 slots.
- `Services` has no slots for `approvals`, `panel_sessions`, `vault`, `inbox`, `taint`;
  the panel reads sibling modules' records instead. `Connections.set_scopes` (preset
  change) has no auth-service implementation yet, so the control is hidden in the app.
- Push previews per browser, PWA icons in PNG, and the curated catalog content (M4).
