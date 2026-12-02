# deploy/

Purpose: the runtime stack for both deployment modes (ARCHITECTURE §1.3) and the host
files the provisioner installs. Decisions: `docs/decisions/0011-ws7-fake-vps-deploy.md`.

| File | What |
|---|---|
| `compose.yaml` | postgres, app, worker (+ `cloud`: caddy; + `local`: token bootstrap) |
| `Caddyfile.tmpl` | rendered by the provisioner (`$site_address`, `$acme_global`) |
| `app-start.sh` | app entry: `selfmcp db upgrade`, then `selfmcp serve` |
| `local-bootstrap.sh` | Local mode: create a static token once |
| `host/` | sshd drop-in, DOCKER-USER script + unit |
| `selfmcp.env.example` | shape of the compose `.env` |
| `images/app.Dockerfile` | app image (WS0) |
| `compose.test.yaml` | throwaway test Postgres (WS0) |

Interface: Cloud = `/opt/selfmcp` written by `selfmcp_installer.provision`.
Local = `make local-up` (state in `deploy/.local/`, git-ignored), then
`make local-smoke`, `make local-token`, `make local-logs`, `make local-down` (keeps data).

Test: `uv run pytest packages/installer -q` (bundle checks), `make local-up local-smoke`,
`make fakevps-e2e`.
