# 0012 — WS2 auth hardening after review

Date: 2026-12-03. Status: implemented by WS2 (M1). Amends ADR 0007. Touches ARCH §5.

## Context
An independent review of WS2 found one blocker, two majors and five minors. Several of the
fixes change the design recorded in ADR 0007.

## Decisions
1. **Consent page `Referrer-Policy: same-origin`** (was `no-referrer`). With `no-referrer`
   Chrome and Firefox send `Origin: null` on the form POST, so the Origin guard rejected
   every real consent. This was checked in a real Chromium. The redirect back to the
   client carries `no-referrer`. HSTS (`max-age=31536000`) is set on consent pages and
   redirects when the issuer is https.
2. **Per-effect scope gate.** `scopes.principal_allows(principal, effect, namespace)`:
   `mcp` allows all; read needs `tools:read` or `tools` (notes namespace: also
   `notes:read`/`notes:write`); write needs `tools` (notes: also `notes:write`); send and
   unclassified need `tools` + `send`; guests never pass. The dispatcher (WS4) must call it
   before running a tool. Until it does, the read-only preset is not enforced.
3. **Client address.** Per-IP limits and `last_ip` use `X-Forwarded-For` only when the TCP
   peer is in `SELFMCP_AUTH_TRUSTED_PROXIES`. The default is loopback plus private ranges,
   which covers Caddy on the compose network; the app port is never public. The client is
   the right-most hop that is not a trusted proxy. `ClientIpMiddleware` puts the address in
   a context variable for the bearer verifier.
4. **CIMD limits.** CIMD fetches (cache misses only) are limited per IP
   (`cimd_per_ip_per_hour`, 30). They also share a global semaphore (`cimd_concurrency`, 4).
   If a stale cached document exists, it is served instead of failing. Client GC now
   covers unused CIMD rows as well as DCR rows: no `last_used_at`, no connection, older
   than 24 h. GC runs when a new DCR or CIMD row is created.
5. **TOTP replay guard in the database.** The last accepted step is stored with an atomic
   conditional upsert into the `settings` key/value table under the key
   `auth.totp_last_step.<owner id>`. This needs no migration, and the guard holds across
   restarts and workers. A column on `owner` would be cleaner (WS0, optional later).
6. **Code reuse revokes the grant.** The connection made from a code has an id derived
   from the code hash (`connection_id_for_code`). When a code is presented again, that
   connection and all its tokens are revoked (RFC 6749 §4.1.2), with no back-reference
   column.

## Consequences
- Shared changes for the integrator: WS4 wires decision 2 and adds an integration test
  (read-only principal → `send`/`write` tool → `denied`). WS7 adds HSTS in Caddy for all
  paths and keeps Caddy's default X-Forwarded-For handling. WS0 may set uvicorn
  `forwarded_allow_ips`; this is not required, because WS2 reads XFF itself.
- If the app is ever exposed without a proxy on a private network, peers on that network
  can choose their own rate-limit bucket. To prevent that, narrow
  `SELFMCP_AUTH_TRUSTED_PROXIES`.
