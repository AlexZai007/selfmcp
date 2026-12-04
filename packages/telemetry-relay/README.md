# selfmcp-telemetry-relay

Purpose: the stateless relay between servers and the statistics collector (ARCH §12.2,
S23): strips client IPs, forwards only bodies of the published payload shape. Collector
rules, retention and the published catalog allow-list: `docs/TELEMETRY.md`. Nobody hosts
it yet (ADR 0002 Q4, B8); tests run it on 127.0.0.1 only. Decisions: ADR 0074, ADR 0075.

Interface:
- `create_app(collector_url, allow_list=None, client=None)`: Starlette app.
  `POST /v1/stats` (`application/json`, ≤ 4,096 bytes) → `parse_relay_body` → forward the
  body with only `content-type` → `204`; `400` wrong shape, `413` too large, `415` wrong
  type, `502` collector down. `GET /healthz`.
- `selfmcp-telemetry-relay` entry point (`config_from_env`): `SELFMCP_RELAY_COLLECTOR_URL`
  (required, https; http only on loopback), `SELFMCP_RELAY_ALLOW_LIST` (required, ADR
  0084), `SELFMCP_RELAY_HOST`/`_PORT`; uvicorn with no access log and no proxy headers,
  so the client address is never read or written.
- Schema and rules: `selfmcp_core.contracts.stats`.

Test: `uv run pytest packages/telemetry-relay -q` (in-process and a real local HTTP run
with a stand-in collector).
