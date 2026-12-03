# 0026 — WS-C5: devices, identity from the credential, consent default

Date: 2026-12-03. Status: accepted (done locally). Implements PLAN M2a WS-C5: ADR 0018,
ADR 0020 #27-#33, ADR 0021; fixes F8 (identity side), F10 (overview, commit author helper).
Touches ARCH §5.1, §5.3, §5.5, §5.6, §22 D9.

## Context
WS-C0 added `Principal.principal_id/client_verified`, `CallContext.device`, the `device` and
`device_fact` tables and `client_connection.{principal_id, client_verified}`. Nothing filled
them. ADR 0021 changed the consent default after ADR 0020 #27 ("Read-only for everyone").

## Decisions
1. **Identity is enriched in one place.** `devices.DeviceAwareVerifier` wraps the auth
   verifier: after the token is verified it reads the connection's identity columns and the
   device row, and puts the enriched `Principal` and a `DeviceView` snapshot into the token
   claims. Static tokens count as verified (owner-issued). A revoked device makes every token
   bound to it fail at once (IMP-9); a device of another principal is never attached.
   The lookup is uncached (two indexed reads per request) so revocation is immediate.
2. **Owner surfaces refuse guest credentials** (IMP-10) and `{device:facts}`-only helper
   tokens. The facts route sees guests only to answer 403 itself.
3. **Consent default (ADR 0021) as a setting.** `SELFMCP_CONSENT_DEFAULT_POLICY` =
   `official_full` (default) | `read_only` (ADR 0020 #27 behaviour). With `official_full`,
   Full assistant is pre-selected only for a verified client of family `claude-code`,
   `claude-web` or `codex` **and** a strong owner factor (`SELFMCP_CONSENT_FULL_FACTORS`,
   JSON list, default `["passkey","password_totp"]`). M2a has no passkeys and every consent asks password +
   TOTP, so official apps get Full assistant today; set `["passkey"]` for ADR 0021 literally
   once passkeys land (M3). Everything else gets Read-only.
4. **Two-step consent.** Step 1: client identity, "official app" label with what it does not
   prove, "only continue if you started this yourself", request IP country + User-Agent,
   10-minute expiry, preset, owner password + TOTP. Step 2 (only after the owner
   authenticated, so device names never leak to whoever opens the URL): device picker with
   no default, the last-used client per device, a warning that lists existing connections of
   the same client (never revokes, #31), and "trust this connection as Codex" for unverified
   DCR Codex only, binding the connection id (#32). Step 2 is a signed blob bound to the
   transaction hash, typed, with a 5-minute lifetime, and single use.
5. **The picker answer reaches the connection through a pending binding** keyed by the
   connection id derived from the code hash, applied at the token exchange. In-process
   memory is enough with one app worker (ARCH §5.7); a restart in between leaves the
   connection with "device unknown", which grants nothing.
6. **IP country without a GeoIP database.** No new dependency in M2a: private ranges show
   "local network", public ones "unknown" unless a lookup is plugged into `ConsentDevices`.
7. **Overview identity block** is template-only: verified family names are fixed strings,
   unverified ones read "a client that calls itself X (unverified)", the client label is
   never shown, device names and guest/space names are reduced to safe characters, and role
   words (`owner`, `guest`, `admin`) are removed from names on the guest line (IMP-6).
8. **Applicability flags, never hides** by default; an account surface or a device without
   facts is `unknown`, never "missing". `get_skill` and the "hide when not applicable" option
   are provided as helpers (`devices/skills.py`) for the front to call.

## Why
Identity must come from the credential record only, or scopes, notes rules and approvals can
be talked around. The consent default follows the owner's ADR 0021 while keeping ADR 0020's
safer behaviour one setting away.
