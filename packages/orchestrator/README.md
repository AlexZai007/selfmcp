# orchestrator

Purpose: the only holder of docker.sock. An allow-listed HTTP API to install connector
artifacts and run connector containers (ARCH §4.7, §4.8; ADR 0029).

Interface:
- HTTP (bearer `SELFMCP_ORCH_TOKEN`, core network only): `/installs`, `/runners/{id}/
  start|ensure|restart|touch|stop|remove|logs|stats|scrub`, `/artifacts/{key}`; see `app.py`.
  Nothing else of the Docker API is reachable.
- `client.OrchestratorClient` (HTTP) and `testing.FakeOrchestrator` (real engine over
  `FakeDocker`) implement `client.OrchestratorAPI`; `bridge_client.BridgeClient` talks to a
  runner's bridge socket; `mapping.run_spec()` turns an approved manifest into a `RunSpec`.
- Rules: per-instance lock (second start refused, restart = stop, wait, start), service budget
  `SELFMCP_SERVICE_BUDGET_MB`, on-demand cap + LRU + idle stop, backoff 1/5/30/120 s then
  `error`, one install at a time (queue 3), per-runner networks (`none` internal, `allow` via
  the egress proxy with no DNS; internal and no CIDRs unless `FIREWALL=host`, then rule
  files + apply ack; `public`), bridge socket by volume
  `subpath` (Engine >= 26; `ALLOW_LEGACY_ENGINE=1` = bind-backed volume for dev only),
  remove = copy volume to trash, verify, then remove. Logs are scrubbed (`scrub.py`).
  CIDR rules use the shared deny list `selfmcp_core.netdeny`; `run_spec()` refuses
  `{config.x}` hosts that are internal names, numeric IPv4 or whole-TLD wildcards. An image
  installs core with `--no-deps` (only that stdlib module is imported, ADR 0031).
- Settings: `config.Settings` (`SELFMCP_ORCH_*`). Run: `selfmcp-orchestrator`.

How to test:
- `uv run pytest packages/orchestrator` (FakeDocker, no daemon).
- `uv run pytest tests/integration/runners` (real Docker; builds `deploy/images/runner-*`,
  `egress-proxy` if missing). Registry installs need
  `docker compose -f deploy/compose.test.yaml --profile registries up -d`.
