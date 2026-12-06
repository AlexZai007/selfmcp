# selfmcp-telemetry-relay

Purpose: the statistics collector the project hosts (ADR 0105), plus the older stateless
relay (ADR 0075). Payload shapes, retention and the published allow-list:
`docs/TELEMETRY.md`.

Interface:
- `collector.create_collector_app(store, allow_list, ...)`: `POST /v1/heartbeat` (≤ 1 KB)
  and `POST /v1/stats` (≤ 4 KB) → schema check → stored once per id and hour/day → `204`;
  `400`/`413`/`415`/`429`. `GET /stats` the owner dashboard (proxy secret header or
  basic auth; `404` when neither is set). `GET /healthz`.
- `store.CollectorStore(path)`: SQLite; no address or header is ever passed to it;
  `prune()` applies retention (runs once a day on the first accepted request).
- `dashboard.render(store, now, span)`: HTML + SVG, no script, CSP by style hash.
- Entry points: `selfmcp-telemetry-collector` (`SELFMCP_COLLECTOR_DB`,
  `SELFMCP_RELAY_ALLOW_LIST` required, `SELFMCP_COLLECTOR_HOST`/`_PORT`/
  `_TRUST_FORWARDED`/`_RATE_PER_HOUR`/`_DASHBOARD_PATH`/`_DASHBOARD_PASSWORD`/
  `_DASHBOARD_PROXY_SECRET`); `selfmcp-telemetry-relay` (forwarder,
  `SELFMCP_RELAY_COLLECTOR_URL`). Both run uvicorn with no access log, no proxy headers.
- Deploy: `deploy/images/telemetry-collector.Dockerfile`,
  `deploy/cloud/compose.collector.yaml`.

Test: `uv run pytest packages/telemetry-relay -q` (in process, real local HTTP, privacy:
no address in the database file, closed set only).
