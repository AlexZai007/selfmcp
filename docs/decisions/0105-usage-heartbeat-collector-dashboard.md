# 0105 — Usage statistics: hourly heartbeat, hosted collector, owner dashboard

Date: 2026-12-06. Status: accepted. Touches ARCH §12.2, `docs/TELEMETRY.md`,
`contracts.stats`, `contracts.bundle` (`SETTINGS_NOT_EXPORTED`), `modules/telemetry`,
`packages/telemetry-relay`, the panel (Advanced → Usage statistics), the wizard disclosure.
Reads ADR 0002 Q4, 0074 #6, 0075, 0080 #6/#7.

## Context
The owner wants to know how many people use SelfMCP and how: installs, daily/weekly/
monthly active, online now, versions in use. The daily report (ADR 0075) cannot answer
that: its id changes every day by design, and nobody hosted an endpoint, so nothing was
ever sent.

## Decisions
1. **A second, separate report: the hourly heartbeat** (`HEARTBEAT_FIELDS`, 7 fields,
   closed sets only): `install_id` (128 random bits, made on first use, stored in
   `settings`, derived from nothing; the owner replaces it with **New install id** in the
   panel or `selfmcp telemetry rotate-id`), `version`, `mode` (`cloud`, `local`,
   `cloud-tenant` when `SELFMCP_TELEMETRY_TENANT=1`), `active_clients` (connections used in
   the last hour: `0`, `1`, `2-3`, `4+`), `client_families` (subset of the four families),
   `calls` (last hour: `0`, `1-10`, `11-100`, `100+`), `connectors` (installed count:
   `0`, `1-2`, `3-5`, `6-10`, `11+`). No names, tool names or content.
2. **The daily report is unchanged** and keeps its daily id: it is never sent with the
   install id, so the richer daily data (modules, OS, errors, catalog ids) cannot be
   linked across days or to a heartbeat. This is why the heartbeat is a separate POST,
   not a new field.
3. **Same rule, same lock.** Both need the wizard's yes, no `SELFMCP_TELEMETRY=0` and a
   non-empty endpoint. The heartbeat runs inside the daily sender's tick and advisory lock
   (ADR 0080 #6); "due" = last heartbeat ≥ 50 min old, so restarts and several processes
   never send two in an hour, and loop drift never skips one. No retry. Its last bytes and
   the HTTP answer are kept (`settings.telemetry.last_heartbeat`) so the panel shows them.
   The install id and last heartbeat are **not exported** on a move (a new server = a new
   install).
4. **Default endpoint `https://selfmcp.dev`** (`DEFAULT_ENDPOINT`; `/v1/heartbeat`,
   `/v1/stats`), so fresh installs report after the wizard choice (default on). Env
   override stays; an empty value turns sending off. Resolves the "who hosts" half of
   ADR 0002 Q4 for statistics: the project, on the SelfMCP Cloud host.
5. **Collector instead of relay + collector.** `packages/telemetry-relay` gains
   `selfmcp-telemetry-collector`: Starlette + SQLite on a volume (one small file, no
   extra database service). Shapes checked by the same contract functions; dedup per
   (install id, UTC hour) and (daily id, UTC day). The relay (ADR 0075 #7) stays as an
   optional forwarder. Retention: hourly rows 35 days, per-install-day rows 400 days, raw
   daily reports 90 days then aggregates (as promised in TELEMETRY.md).
6. **No IP stored.** The collector reads the address only for a per-address hourly limit
   (default 240/h, so many Cloud tenants behind one address still fit), kept in memory as
   an HMAC under a random per-process key for the current hour. No access log, no
   header stored; the front proxy must not log these paths. A privacy test reads the
   SQLite files' bytes for the address and the user agent. **Country: skipped** — it
   would need a bundled offline address database and its licence; not trivial.
7. **Dashboard** at `GET /stats` of the collector, server-rendered HTML + SVG with the
   panel's visual language (ADR 0101), no script, one `<style>` allowed by its CSP hash,
   hover values as SVG `<title>`, relative links so any mount prefix works. Shows online
   now (heartbeat ≤ 70 min) and its chart (hourly for 7 days, daily peak for 30), installs
   total / new / active per day, DAU/WAU/MAU, versions, modes, families, connectors,
   clients and calls buckets, 7/30-day retention, daily reports with OS, modules, catalog.
   **Auth:** off unless configured. Agent A's console signs the owner in and its front
   proxy adds `x-selfmcp-dashboard-auth: <SELFMCP_COLLECTOR_DASHBOARD_PROXY_SECRET>`;
   until then `SELFMCP_COLLECTOR_DASHBOARD_PASSWORD` (basic auth, user `owner`, ≥ 20
   chars, 30 failed tries per address and hour).
8. **Panel: Advanced → Usage statistics**: on/off and why (no choice yet, owner off,
   `SELFMCP_TELEMETRY=0`, empty endpoint), the exact field lists, last heartbeat and last
   daily report verbatim, a preview of the next ones, on/off (writes the setup state's
   `statistics`), new install id.

## Mount point for the Cloud host (agent A)
- Service: `deploy/cloud/compose.collector.yaml` (`collector`, port 8091 on the edge
  network, volume `collector-data`, read-only root, 128 MB). Image:
  `deploy/images/telemetry-collector.Dockerfile` (not yet in `release-images.json`).
- Front proxy on `selfmcp.dev`: `POST /v1/heartbeat`, `POST /v1/stats` → `collector:8091`
  (public, `log_skip`, `X-Forwarded-For` = the client the proxy saw); the console's
  "Usage" link → `collector:8091/stats` with the proxy secret header added after the
  owner's sign-in (and any client-sent copy of that header removed).

## Why
A random, owner-rotatable id is the smallest thing that makes "how many installs, how
many active, how many online" countable; keeping it out of the daily report keeps the
detailed data unlinkable. SQLite keeps the collector one container with one file.

## Results (2026-12-06)
| Check | Result |
|---|---|
| `uv run pytest packages/server/tests/telemetry packages/telemetry-relay packages/server/tests/panel packages/core/tests` + wizard statistics tests (test DB) | 1238 passed, 1 skipped (live account) |
| `ruff`, `mypy packages` on the touched files | clean (remaining mypy errors are in `packages/cloud`, another workstream's work in progress) |
| gitleaks `dir` over every touched path | no leaks |
| Collector image (amd64) built from the Dockerfile, run read-only | heartbeat `204`, dashboard behind basic auth |
| Owner's test server: the collector as an extra compose project on the stack's edge network, the existing Caddy routes `/v1/*` and `/stats` to it with `log_skip` | a real heartbeat from the owner's stack (sender code of this ADR run once inside the app container, owner's stored choice untouched) answered `204`; dashboard: 1 online, 1 install; no line for these paths in Caddy's log; the SQLite files hold neither the server's nor the client's address |

The test server's Caddyfile was edited by hand (the installer re-renders it on a reinstall);
the Cloud host gets the same routes from its own front proxy.
