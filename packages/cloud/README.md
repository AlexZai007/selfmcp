# packages/cloud — SelfMCP Cloud beta (ADR 0104)

Purpose: run invited testers' SelfMCP stacks on one host. Landing + invite sign-up,
owner console, front proxy config, and a narrow provisioner that drives Docker.

| Part | What |
|---|---|
| `web/` | Starlette app: landing, `/join*`, console (password + TOTP), `/internal/tls-ask` |
| `provisioner/` | token API (`service.py`), stack files (`files.py`), Docker steps (`ops.py`) |
| `control.py` | domains, capacity guard, sign-up flow, rollouts, usage refresh |
| `front.py` | renders the front Caddyfile (routes, on-demand TLS, rate limits, collector) |
| `store.py` | SQLite: invites, tenants, sign-ups, admin, sessions, audit |
| `welcome/` | static owner-setup page served on each tenant's origin |

Interface: `selfmcp-cloud web|provisioner|admin-setup|adopt|invite|front`
(settings: `SELFMCP_CLOUD_*`, see `config.py`). Deployed by `deploy/cloud/`.

Test: `uv run pytest packages/cloud -q`; full flow on a fake VPS: `make cloud-e2e`.
Docs: `docs/CLOUD.md`.
