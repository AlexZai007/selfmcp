# deploy/

Purpose: the runtime stack for both deployment modes (ARCHITECTURE §1.3) and the host
files the provisioner installs. Decisions: `docs/decisions/0011-ws7-fake-vps-deploy.md`.

| File | What |
|---|---|
| `compose.yaml` | postgres, app, worker (+ `cloud`: caddy; + `local`: token bootstrap; + `connectors`: orchestrator, ADR 0032); vaultd = overlays in `packages/vaultd/`, `make vault-stack-e2e` (ADR 0049) |
| `Caddyfile.tmpl` | rendered by the provisioner (`$site_address`, `$acme_global`) |
| `app-start.sh` | app entry: `selfmcp db upgrade`, then `selfmcp serve` |
| `local-bootstrap.sh` | Local mode: create a static token once |
| `host/` | sshd drop-in, DOCKER-USER script + unit, `selfmcp-runner-fw` (applies runner rule files) |
| `selfmcp.env.example` | shape of the compose `.env` |
| `images/app.Dockerfile` | app image (WS0) |
| `compose.test.yaml` | throwaway test Postgres (WS0) |

Interface: Cloud = `/opt/selfmcp` written by `selfmcp_installer.provision`.
Local = `make local-up` (state in `deploy/.local/`, git-ignored), then
`make local-smoke`, `make local-token`, `make local-logs`, `make local-down` (keeps data).
Local mode serves remote connectors only; runner connectors need the `connectors` profile
and the host firewall, i.e. cloud mode or the fake VPS (ADR 0033).

Test: `uv run pytest packages/installer -q` (bundle checks), `make local-up local-smoke`,
`make fakevps-e2e`.
