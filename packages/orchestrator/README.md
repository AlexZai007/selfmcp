# orchestrator

Purpose: the only holder of docker.sock. An allow-listed HTTP API to install connector
artifacts and run connector containers (ARCH §4.7, §4.8; ADR 0029).

Interface:
- HTTP (bearer `SELFMCP_ORCH_TOKEN`, core network only): `/installs`, `/sandbox`, `/runners/
  {id}/start|ensure|restart|touch|stop|remove|logs|stats|scrub`, `/artifacts/{key}`; see
  `app.py`. Nothing else of the Docker API is reachable.
- M4 (`build.py`, ADR 0057): `build=dockerfile` fetches and returns the Dockerfile; with an
  approval + its sha256 it runs rootless BuildKit (never trust `ai`, image must be on a
  runner base); `/sandbox` runs scaffold tests with network `none`, 256 MB, 120 s.
- `client.OrchestratorClient` (HTTP) and `testing.FakeOrchestrator` (real engine over
  `FakeDocker`) implement `client.OrchestratorAPI`; `bridge_client.BridgeClient` = a runner's
  bridge socket (`server_messages`: the connector's own requests); `mapping.run_spec()`.
- Rules: per-instance lock (restart = stop, wait, start), service budget, on-demand cap + LRU
  + idle stop, config files via the bridge and `HOME` on the `mcpdata` volume,
  `volumes/<name>/clear` (copy to trash, verify, remove; ADR 0100), backoff 1/5/30/120 s then `error`, one install at a time (queue 3), networks
  (`none` internal, `allow` via the egress proxy with no DNS; CIDRs only with `FIREWALL=host`;
  `public`), bridge socket by volume `subpath` (Engine >= 26), remove = copy volume to
  trash, verify, then remove. Logs are scrubbed (`scrub.py`).
  CIDR rules use the shared deny list `selfmcp_core.netdeny`; `run_spec()` refuses
  `{config.x}` hosts that are internal names, numeric IPv4 or whole-TLD wildcards. An image
  installs core with `--no-deps` (ADR 0031).
- Settings: `config.Settings` (`SELFMCP_ORCH_*`). Run: `selfmcp-orchestrator`.

How to test:
- `uv run pytest packages/orchestrator` (FakeDocker, no daemon).
- `uv run pytest tests/integration/runners tests/integration/scaffold` (real Docker; builds
  missing images). Registry installs and builds need `--profile registries` of
  `deploy/compose.test.yaml`.
