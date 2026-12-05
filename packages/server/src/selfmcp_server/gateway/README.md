# gateway (WS4)

Purpose: proxy upstream MCP tools. Registry of upstreams (remote Streamable HTTP + in-process
builtins), dispatcher with effect policy, secret slots, async jobs, result scrub/size cap.

Interface (slots provided by `register(ctx)`): `dispatcher` (`GatewayDispatcher`: `dispatch`,
`job_status`, `draft_status`, `execute_draft` for the outbox), `upstreams` (`GatewayRegistry`:
`add_remote`, `providers`, `health`, `sync`), `secrets` (dev.env stub if no one else provides).
- `effects.py` — unclassified = send; annotations only raise; owner globs per upstream.
- `secrets_inject.py` — `{"$secret": "item/field"}` only at declared JSON-pointer slots;
  deny by default: a ref reaches only upstreams bound to it (`SELFMCP_GATEWAY_SECRET_BINDINGS`)
  or the upstream it is named after (`<ns>/...`), for args and header secrets alike. With
  vaultd, argument refs to owner items go to `resolve_bound` first (ADR 0093).
- `upstream_remote.py` — SDK `Client`, dual era, circuit breaker, list_changed watcher.
- `jobs.py` — 25 s soft deadline, then `running` + `job_id`; result stored in `job`.
- WS-C6 (ADR 0024): hidden tools never named in hints (F1); `$secret` needs `vault:use`
  (F2); `check_process_model` refuses `SELFMCP_WEB_WORKERS>1`; jobs cancelled at shutdown
  and pre-boot `running` jobs read as `interrupted` (F3).
- `store.py` — `upstream`/`job` rows (Postgres) or in-memory.
- `taint.py` — session taint (ADR 0041): `source` / `must_draft` rules, 10 min, memory +
  `client_connection`; scope gate = `auth.scopes.entry_missing` (`contracts.scopes`).
- `elicit_relay.py` — upstream questions go to the owner's Inbox (ADR 0036, 0039, 0044);
  relay to the client = `ToolResult.input_required`; CLI `selfmcp inbox ...`; notify on new.
Settings: `SELFMCP_GATEWAY_*` (`settings.py`); M1 secrets file `<data_dir>/secrets/dev.env`.
CLI: `selfmcp upstream add-remote --ns fx --url URL [--header NAME=secret:REF]
[--read GLOB] [--write GLOB] [--send GLOB] [--secret-slot TOOL:/ptr]`, `upstream list|sync`.
Design notes: `docs/decisions/0008-ws4-ws6-gateway-calllog.md`, `0014-ws4-ws6-hardening.md`.
Test: `uv run pytest packages/server/tests/gateway -q` (fakes + remote fixture, no DB); with
the test DB (`make db-up`, `SELFMCP_TEST_DATABASE_URL`): `uv run pytest tests/integration
-m "(m1 or m3) and gateway" -q` (includes the 40 s slow-job test).
