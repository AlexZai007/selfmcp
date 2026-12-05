# connectors (WS-C3)

Purpose: connector lifecycle in the server: install, instances, states, pinning, update
proposals, review, `__setup`, events and rules (ARCH §4, ADR 0017, 0020, 0027). Interface:
- `register(ctx)` (after `auth`): builds a `ConnectorModule` (`get_module(ctx)`), adds
  `GET/POST /c/<instance>/setup`, the builtin `events_recent` provider and the
  `selfmcp connector paste|review|approve|install|rule-add|list|updates|update-show|
  approve-update|retry-install|remove` CLI.
- `registry.ConnectorService`: `ConnectorRegistry` (trust from origin only, single vs
  multiple, service budget, install queue 3, `propose_update`/`decide_update`, `remove`).
- `provider.ConnectorInstanceProvider`: `ConnectorToolProvider`; hides `__*` tools, effects
  and hints by trust, setup link (owner) / "unavailable" (others) when not serving.
- `setup.SetupDriver` + `routes.py`: framed page, block list, `help_hosts`, sensitive
  steps only for `interactive`, fresh-item secret outputs, answers scrubbed, never stored.
- `elicitation.gate_call`: link or URL-mode `InputRequiredResult` + signed `requestState`.
- `events.EventCollector` (`ConnectorEvents`), `NotificationRules`, `bridge.BridgeGateway`
  (long-poll + `secret_update` re-validation), `review.ReviewBackend` (offline paste).
- `front.ConnectorFront` = slot `connectors`: `connect` (paste -> install at once under
  the owner's Permissions, else draft + review link; `manage` remove/restart/update/
  set_network/set_secret/configure/copy/clear_data, ADR 0096, 0100) and
  `cold_start_hints` (F6, F12). `runsettings.RunSettings`: args, env, files, copies, data
  folder of one MCP (ADR 0100). `pkgmeta`: latest
  version + README env hints from npm/PyPI.
- `runner.RunnerOrchestrator` (lifecycle port over the orchestrator + bridge socket; reads
  the bridge's message stream, so runner connectors can ask, ADR 0044), `hub.ConnectorHub`
  (instances for the gateway, ADR 0032), `remote_net.PinnedTransport` (SSRF guard, ADR 0033).
- `notify/` (opt-in sinks, `notify-*` CLI, own README), `export_cli.py` (`export`), M2b.
- Ports in `ports.py`; stores `store.py`; secrets: `vault_store.py` (vaultd, ADR 0049) or
  the M2a file `secrets.py` without a vault; settings `SELFMCP_CONNECTORS_{STORE,...}`.

Test:
- `uv run pytest packages/server/tests/connectors -q` (uses WS-C4 fixtures in-process)
- with DB: `SELFMCP_TEST_DATABASE_URL=postgresql://selfmcp:selfmcp@127.0.0.1:55432/selfmcp
  uv run pytest packages/server/tests/connectors -q`
