# deploy/

Purpose: the runtime stack for both deployment modes (ARCHITECTURE §1.3) and the host
files the provisioner installs. Decisions: `docs/decisions/0011-ws7-fake-vps-deploy.md`.

| File | What |
|---|---|
| `compose.yaml` | postgres, one-shot migrate, app, worker (+ `cloud`: caddy; + `local`: token bootstrap; + `connectors`: orchestrator, ADR 0032); vaultd = overlays in `packages/vaultd/`, deployed by the installer by default (ADR 0049, 0064, 0070) |
| `Caddyfile.tmpl` | rendered by the provisioner (`$site_address`, `$acme_global`) |
| `db-migrate.sh` | `migrate` service: migrations as the owner `selfmcp`, then grants for the app role `selfmcp_app` (ADR 0070) |
| `app-start.sh` | app entry: `selfmcp serve` as `selfmcp_app` (no superuser) |
| `local-bootstrap.sh` | Local mode: create a static token once |
| `host/` | sshd drop-in, DOCKER-USER script + unit, `selfmcp-runner-fw` (applies runner rule files) |
| `selfmcp.env.example` | shape of the compose `.env` |
| `images/app.Dockerfile` | app image (WS0); reproducible content, `make image-repro` (ADR 0070) |
| `compose.test.yaml` | throwaway test Postgres (WS0) |
| `compose.backup.yaml`, `host/selfmcp-backup*`, `images/backup.Dockerfile` | backup runner one-shot + nightly/weekly timers (ADR 0078) |
| `compose.updater.yaml`, `images/updater.Dockerfile`, `release-images.json` | updater overlay and image, release image list (ADR 0076, 0082) |
| `cloud/` (`compose.cloud.yaml`, `host-install.sh`), `images/cloud.Dockerfile`, `images/front-caddy.Dockerfile` | SelfMCP Cloud host: front proxy, control plane, collector (ADR 0104, `docs/CLOUD.md`) |
| `compose.ops.yaml` | `-f` overlay for `selfmcp export`/`import` one-shots (ADR 0075) |

Interface: Cloud = `/opt/selfmcp` written by `selfmcp_installer.provision`.
Local = `make local-up` (state in `deploy/.local/`, git-ignored), then
`make local-smoke`, `make local-token`, `make local-logs`, `make local-down` (keeps data).
Local mode serves remote connectors only; runner connectors need the `connectors` profile
and the host firewall, i.e. cloud mode or the fake VPS (ADR 0033).

Test: `uv run pytest packages/installer -q` (bundle checks), `make local-up local-smoke`,
`make fakevps-e2e`.
