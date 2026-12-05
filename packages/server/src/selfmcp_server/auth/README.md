# auth (WS2)

Purpose: who may call `self`. Static bearer tokens, the token verifier for the MCP front,
and our own OAuth 2.1 authorization server (ARCH §5, ADR 0007).

Interface:
- Slot `token_verifier` = `SelfTokenVerifier` (SDK `TokenVerifier`); `AccessToken.claims["principal"]`
  is the `Principal`. `principal_from_token(at=None)` reads it (default: current request).
- `protect(asgi_app, verifier)` → 401 + `WWW-Authenticate: Bearer resource_metadata=...`;
  `sdk_auth_settings(svc)` for an SDK server; `get_service(ctx)` → `AuthService`.
- Routes: `/.well-known/oauth-authorization-server` (+ `openid-configuration`),
  `/.well-known/oauth-protected-resource[/mcp]`, `/oauth/authorize|token|register|revoke`.
- `OriginGuardMiddleware`: unsafe requests to `/oauth/authorize`, `/panel`, `/approve` need
  `Origin` = own origin and `Sec-Fetch-Site: same-origin` (plus a CSRF cookie in handlers).
- `principal_allows(principal, effect, namespace)` (`scopes.py`): per-effect gate the
  dispatcher must call before a tool runs. `ClientIpMiddleware` + `current_client_ip()`:
  client address, X-Forwarded-For only from `SELFMCP_AUTH_TRUSTED_PROXIES` (`clientip.py`).
- CLI: `selfmcp token create --label L [--mode] [--expires 90d] [--scopes full|read-only]
  [--family] [--eval-run-id] [--token-file]`, `token list`, `token revoke <id>`,
  `selfmcp admin bootstrap --token-file F [--password-file P]` (idempotent).
- Settings: `AuthConfig`, env `SELFMCP_AUTH_*` (TTLs, limits, Argon2, CIMD, verified hosts).
  Store: `sql` (Postgres), `memory` when `SELFMCP_USE_FAKES=1` (refused in prod).

Files: `service.py`, `routes.py`, `clients.py` (CIMD/DCR, badge, family), `cimd.py` (SSRF guard), `owner.py`, `ratelimit.py`, `guard.py`, `clientip.py`, `store[_sql].py`, `verifier.py`,
`guest.py`: guest sign-in (8-digit mailed code, `smcp_gat_`/`smcp_grt_`) under `/s/<token>/oauth/*`.

Test:
`uv run pytest packages/server/tests/auth -q` (memory store; Postgres cases skip), and with
`SELFMCP_TEST_DATABASE_URL=postgresql://selfmcp:selfmcp@127.0.0.1:55432/selfmcp` for both;
`-m perf`: p95 of `/oauth/token` < 200 ms. Guest sign-in: `packages/server/tests/guest_front`.
