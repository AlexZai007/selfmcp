# 0042 — WS-UpOAuth: upstream OAuth client

Status: accepted (M3). Scope: `packages/server/src/selfmcp_server/gateway/oauth_client.py`.

## Context
ARCH §4.6 makes SelfMCP the OAuth client of connectors: remote MCPs that answer 401 +
protected resource metadata, and runner connectors with `auth.oauth` (mail: Gmail, Outlook).
Security critique S14 asks for a `state` bound to the owner's session, PKCE, an issuer check
and a "connected as" confirmation. ADR 0040 left the client to this workstream, on
`httpx` + `cryptography`, with the table `upstream_oauth_state`.

## Decisions
1. **Three steps, nothing stored before the owner confirms.** `begin` -> `complete` returns
   a `PendingLink` ("connected as <account>") held in process memory for 10 min ->
   `confirm` writes to the vault, `discard` revokes at the service. A restart between the
   redirect and the confirmation only costs a new login (one web worker, ADR 0024).
2. **State.** 32 random bytes; only its SHA-256 is stored. The row binds principal, panel
   session hash, instance and issuer; it is consumed by the first callback whatever the
   outcome (atomic `UPDATE ... WHERE used_at IS NULL RETURNING`), lives 10 min, and expired
   rows are purged on the next `begin`. `panel_session=None` exists for a CLI path only and
   never matches a browser session.
3. **`verifier_sealed` holds the whole flow context**, sealed with purpose `oauth_state`
   and AAD `state_hash || upstream_id`: PKCE verifier, client id/secret, token slot,
   resource. No schema change, nothing of a login survives in memory.
4. **Issuer checks.** Metadata must name the issuer it was fetched for (RFC 8414 §3.3). The
   `iss` response parameter must match when present and is required when the server
   advertises it (RFC 9207). The token endpoint always comes from the metadata of the
   issuer stored with the state. ID token `iss`, `aud`, `exp` and `nonce` are checked; the
   signature is not (token received from the token endpoint over TLS, OIDC Core §3.1.3.7).
   The nonce is derived from the state, so it needs no storage. One relaxation: a
   multi-tenant discovery document may answer with a `{tenantid}` path segment (same
   origin, same other segments); the ID token issuer must then be the template with the
   token's own `tid`.
5. **PKCE S256 always.** A server that lists methods without S256 is refused. A server
   discovered from a remote MCP must advertise S256 (MCP authorization spec); a
   manifest-declared server that does not advertise methods still gets S256. Which of the
   two rules applies is decided once in `begin` and travels in the sealed context, so
   `complete` cannot disagree after the state is burned.
6. **Client identity order:** owner-provided client (slots) -> our CIMD (only when the
   server supports it and the public URL is https) -> the DCR registration of the existing
   grant -> a new DCR registration -> `OAuthClientNeeded`.
7. **"Connected as"** = verified e-mail, else `preferred_username`, `name`, `sub` from the
   ID token, else the userinfo endpoint, else unknown (the panel must say so). `openid` and
   `email` are added to the request only when the server lists them. Labels lose every
   character of Unicode category Cc, Cf, Cs, Zl, Zp (control, bidi, zero-width, BOM, line
   separators; ADR 0004) and are cut to 200 characters.
8. **Storage.** The access token goes to the manifest's `token_slot`; everything else
   (refresh token, client, endpoints, expiry, account) is one JSON in the core-reserved
   output slot `__oauth_grant`. The `__` prefix is not a valid manifest slot name, so a
   connector can neither declare nor read it. On refresh the grant is written first, so a
   rotated refresh token is never lost.
9. **Refresh** is pulled (`ensure_fresh` before a runner start / remote call), one at a
   time per instance, 120 s before expiry. `invalid_grant`, `invalid_client` and
   `unauthorized_client` mean `OAuthReauthRequired`; anything else is transient. A token
   without expiry is re-read from the vault at most every 5 min (each resolve is audited
   and rate limited); a 401 from the service is answered with `force=True`. If the token
   write fails after the grant write, the next call refreshes again.
10. **Outbound requests** go through `connectors.remote_net` (https only, public hosts,
    pinned resolution, no env proxies), no redirects, 256 KiB cap, 10 s timeout. Server
    error text never reaches messages: only the RFC 6749 error code does.
11. **Provider parameters** live in one table (`ISSUER_PARAMS`): Google needs
    `access_type=offline` + `prompt=consent` to issue a refresh token. A query already
    present in the authorization endpoint is kept, minus keys that would duplicate ours.
12. **Foreign issuer (mix-up).** A remote MCP names its own authorization server, and
    nothing ties that server to the remote: a hostile remote can point at a legitimate
    service, get the owner to log in there and then receive that service's token as a
    bearer. RFC 8707 `resource` is sent, but we cannot verify that the server honours it.
    So when the issuer was discovered from the remote and its host/port differs from the
    remote's, `PendingLink.issuer_is_foreign` / `LinkStatus.issuer_is_foreign` is true
    (kept in the grant). The panel must then show the issuer host prominently with a
    warning on the "connected as" screen, before "Confirm". A manifest-declared server is
    never foreign (the manifest is reviewed). Not done: refusing by token audience. The
    access token is opaque to a client, few servers return an audience, and its form
    varies, so a check would mostly produce false refusals.
13. **Scrubber.** Access/refresh/ID tokens and client secrets are registered. `state`, the
    PKCE verifier and the authorization code are not: single use, dead once burned, and
    the scrubber's set only grows. Rotated access tokens still accumulate there; an
    expiring set is a `core.scrub` matter (open, see below).
14. **Unconfirmed logins are revoked** at the service (best effort) when a newer login
    replaces them, when they expire or are evicted, and after `forget` (on the next
    login/confirm/discard). Exception: no revocation when the login that is kept is for
    the same issuer, client and account, because some services revoke the whole consent,
    not one token. `forget` never drops a lock that a refresh holds.

## Why
The pending step is the S14 fix itself: an attacker who gets the owner to finish a login
with the attacker's account is stopped by the session binding, and a wrong account that
still slips through is visible before any token is usable. Keeping the grant in the vault
(not in a table) keeps one place for secrets and makes service connectors survive locks.

## Not done here (wiring owned by other workstreams)
Routes `/oauth/upstream/callback` and `/oauth/client-metadata.json`, the panel "Connect" /
"connected as" screens, `declare_slots` with `output_slots(token_slot)`, calling
`ensure_fresh` and re-injecting file slots, client id/secret slots in the mail manifest.

Wiring requirements for those workstreams:
- **Panel:** show `issuer` always; when `issuer_is_foreign`, show its host with a warning
  and no pre-selected "Confirm". Say "account not reported" when `account` is None.
- **Every `declare_slots` call** of an OAuth instance (install, reconfigure, manifest
  update) must include `output_slots(token_slot)`: vaultd replaces the whole slot set and
  trashes the binding of any slot it omits, so leaving out `__oauth_grant` silently drops
  the grant (the instance then falls back to `auth_required`).
- **Runner injection must never resolve `__oauth_grant`** (refresh token + client secret).
  Today this holds because injected slots come from the manifest and the parser rejects
  the `__` prefix (tested); vaultd itself accepts any slot name, so a vault-side rule
  (`__*` resolvable by the server role only) is the proper boundary. Open, vaultd owner.
- **Scrubber growth** (`core.scrub`): one alternation regex over every value ever
  registered, recompiled on each add. Needs a bounded or expiring set. Open, scrub owner.
- A service call that answers 401 with a token that has no expiry: `ensure_fresh(force=True)`.
