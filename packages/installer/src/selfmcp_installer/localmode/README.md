# installer/localmode (WS-Flow)

Purpose: `selfmcp-install start --local` (ARCH §1.3; PLAN M5 "Local mode"): SelfMCP on
this computer with Docker Desktop, compose `local` profile, `http://127.0.0.1:<port>/mcp`
(ADR 0063).

Interface:
- `docker_preflight(host, data_dir) -> DockerFacts`: Docker Desktop installed and running,
  Linux containers, Compose v2, >= 1.8 GB memory for Docker, >= 5 GB free disk; Windows
  also WSL 2 (`wsl -l -v` read by layout, any language). Each failure is one plain
  `NeedsUser` instruction; nothing is installed or changed.
- `LocalPreflightPhase` ("preflight"), `LocalProvisionPhase` ("provision"):
  port pick (default 8765, next free), `~/.selfmcp/local/local.env` (owner-only, kept),
  `docker compose -p selfmcp ... up -d --remove-orphans` with the vaultd overlays,
  `/healthz` wait, vault tables to vaultd's own role (`ensure_vault_role`, ADR 0073),
  canonical URL. Phase 3 "ssh" is skipped by the contract. Bundle: `_deploy` in the
  wheel, else `deploy/` + `packages/vaultd` of a checkout; images: `--app-image` /
  `--vaultd-image`, else `local.env`, else the release pin.
- `LocalSetupToken`: the owner-setup token via `docker compose exec -T app selfmcp admin
  setup-token` (memory only). `local_phases(ctx)` wires it into `FlowContext`.
- Docker volumes are never removed by the installer.

Seams: `Host` (kind, env, runner) so macOS and Windows run on any OS;
`ctx.extra["http_get"]`, `["port_free"]` in tests.

Test: `uv run pytest packages/installer/tests/localmode -q`.
