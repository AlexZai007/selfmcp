# 0007 — WS2 auth: how the M1 authorization server is built

Date: 2026-12-03. Status: implemented by WS2 (M1). Touches ARCH §5, PLAN M1 WS2.

## Context
ARCH §5 fixes the endpoints and rules; a few mechanics were left open, and a few PLAN
items cannot be met exactly with what exists in M1.

## Decisions
1. **One-page login + consent.** `GET /oauth/authorize` shows the client identity, verified
   badge or warning, scope preset, mode and the password + TOTP fields together. Every
   authorization is a fresh owner login (no session, no SSO from a panel cookie); the
   consent choice is submitted in the same POST as the factors, so it is bound to that login.
2. **Stateless consent transaction.** Request parameters are carried in an HMAC-signed blob
   (key derived from `/data/secrets/server.key`, 10 min TTL) plus a double-submit CSRF
   cookie whose value is inside the signed blob. Works with several workers; nothing to GC.
3. **Scopes.** Presets `full` (all §5.3 scopes except `admin`, plus the M1 catch-all `mcp`)
   and `read-only` (`notes:read`, `tools:read`; `tools:read` names "tools, read effect
   only"). Explicit `scope` requests narrow the preset; refresh may narrow further.
   Per-scope enforcement lives in consumers from M2; M1 consumers treat `mcp` as all.
4. **Rotation.** Every refresh rotates; refresh TTL slides 30 d. Presenting a used refresh
   token revokes the whole family and its connection (one connection = one family).
   Revoking a refresh token via RFC 7009 revokes the connection; an access token only itself.
5. **CIMD fetch** runs in-process in M1 (egress helper later): https only, single-label and
   internal names denied, one DNS resolution, every address must be public, connect to the
   pinned IP with SNI/Host = name (TLS still verifies the name), no redirects, 5 s, 64 KB.
   Documents are cached 1 h and served stale up to 24 h if the origin fails.
6. **Verified badge** = CIMD host on `SELFMCP_AUTH_VERIFIED_CIMD_HOSTS`, or all redirect URIs
   on the claude.ai callback list. Family (default mode) is a UX hint from the same data
   plus `client_name` for loopback clients; it never grants anything. A DCR client with a
   loopback redirect cannot be verified (any local program can register one), so **Codex
   via DCR shows "unverified"** unless it uses CIMD from a trusted host. Exact URLs: WS-V 4.
7. **Limits are in-process** (sliding windows, per-IP exponential lockout, semaphore of 2
   around Argon2) and are checked before hashing; a restart resets them.
8. **DCR GC** runs at each registration (unused DCR clients older than 24 h with no
   connection are deleted) instead of a background job.
9. **PRM** is served by our routes (SDK `ProtectedResourceMetadata` model) at the RFC 9728
   path and the root alias; `protect()` wraps an ASGI app with the SDK bearer middleware.
10. **Bootstrap**: `selfmcp admin bootstrap --token-file F [--password-file P]` creates the
   owner (Argon2id, TOTP secret encrypted with the server key, `otpauth://` URI printed
   once) if absent, and writes a static token to `F` (0600) unless `F` already holds a valid
   one. Idempotent.
11. **Not in M1**: passkeys and recovery codes (M2), device registration (ADR 0004; the
   `device_id` field is passed through when set). Replayed-flow fixtures are synthetic
   client shapes until WS-V item 4 records real ones.

## Consequences
- ARCH §5.3 should mention `tools:read` and the `mcp` catch-all (integrator).
- Running several app replicas would need shared rate-limit state (not planned for alpha).
