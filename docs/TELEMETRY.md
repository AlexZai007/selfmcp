# Minimal usage statistics

What a SelfMCP server sends to the project, when, how to turn it off, and what happens to
it after it leaves the server. Requirement: REQUIREMENTS "Analytics" (on by default,
opt-out, disclosed at install). Design: ARCHITECTURE §12.2 (S23, §22 D5), ADR 0074 #6,
ADR 0075, ADR 0105 (heartbeat, collector, dashboard).

Two kinds of report go to the same place:

- an **hourly heartbeat** (7 fields, a random install id the owner can replace), which
  lets the project count installs, active installs per day/week/month and installs
  online now;
- a **daily report** (10 fields, an id that changes every UTC day), with coarse counts of
  how the server is used.

## When anything is sent

All three must hold, or nothing is gathered, stored or sent:

1. **The install wizard asked and the owner left it on.** The choice is made on the
   wizard's statistics page, which shows the text below (`selfmcp_installer.wizard.
   statistics.DISCLOSURE`). Before that choice nothing is sent, even though the default is
   on.
2. **`SELFMCP_TELEMETRY` is not `0`.** Setting `SELFMCP_TELEMETRY=0` in the server's
   environment turns statistics off for good, whatever the wizard said.
3. **The endpoint is not empty.** The default is the project's collector,
   `https://selfmcp.dev` (`contracts.stats.DEFAULT_ENDPOINT`; paths `/v1/heartbeat` and
   `/v1/stats`). `SELFMCP_TELEMETRY_ENDPOINT` overrides it (https in prod: the server
   refuses to start with a plain-http, credential- or query-carrying one); setting it to
   empty turns sending off like `SELFMCP_TELEMETRY=0`.

The owner can change the choice at any time in the panel: **Advanced → Usage statistics**
shows whether anything is sent and why not, the last heartbeat and the last daily report
exactly as sent, what the next ones would be, an on/off button (it writes the same
`statistics` choice) and **New install id**.

**Heartbeat:** at most one per hour (the hourly loop skips it when the last one is less
than 50 minutes old, so restarts and several processes never send two). Not retried: a
failed one waits for the next hour. Its last bytes and the collector's answer are kept in
the `settings` table (`telemetry.last_heartbeat`).

**Daily report:** at most **one payload per UTC day**. The exact bytes are stored first (table
`stats_report`), then sent; a failed send is retried with the same bytes (up to 5 times
that day). `selfmcp telemetry last` prints the last stored payload and heartbeat exactly as sent (the
panel shows the same); `selfmcp telemetry show` prints what today's payload and the next
heartbeat would be, without storing or sending them; `selfmcp telemetry rotate-id`
replaces the install id. Several server processes never send twice: one Postgres
advisory lock covers each daily send (ADR 0080 #6).

**Moving to another server** (`selfmcp export` / `selfmcp import`): the owner's choice
travels in the archive, because the new server's wizard does not ask again once the owner
exists. An opt-out on either server wins; otherwise a yes on either stands; if neither
was ever asked, nothing is sent (ADR 0080 #7). `SELFMCP_TELEMETRY=0` on the new server
still turns it off. The install id does **not** travel (`SETTINGS_NOT_EXPORTED`): the new
server makes its own.

## The heartbeat

Exactly seven fields (`selfmcp_core.contracts.stats.HEARTBEAT_FIELDS`), each a closed set
or a coarse range. Example (the snapshot test pins it to
`packages/server/tests/telemetry/heartbeat.snapshot.json`):

```json
{
  "active_clients": "2-3",
  "calls": "11-100",
  "client_families": [
    "claude-code",
    "other"
  ],
  "connectors": "3-5",
  "install_id": "5f0c5f0c5f0c5f0c5f0c5f0c5f0c5f0c",
  "mode": "cloud",
  "version": "0.1.0"
}
```

| Field | Values | Source |
|---|---|---|
| `install_id` | 128 random bits as hex | made on first use, kept in `settings` (`telemetry.install_id`); derived from nothing; **New install id** in the panel or `selfmcp telemetry rotate-id` replaces it |
| `version` | release version | the running app |
| `mode` | `cloud`, `local`, `cloud-tenant` | deployment mode; `cloud-tenant` when SelfMCP Cloud runs the server (`SELFMCP_TELEMETRY_TENANT=1`) |
| `active_clients` | `0`, `1`, `2-3`, `4+` | AI client connections used in the last hour (not revoked, eval runs excluded) |
| `client_families` | subset of `claude-code`, `claude-web` (claude.ai and Claude Desktop), `codex`, `other` | families of those connections; anything unknown is `other` |
| `calls` | `0`, `1-10`, `11-100`, `100+` | tool calls in the last hour, eval runs excluded |
| `connectors` | `0`, `1-2`, `3-5`, `6-10`, `11+` | installed connectors, counted only (no ids, no names) |

## The daily report

Exactly ten fields (`selfmcp_core.contracts.stats.STATS_FIELDS`), each a closed set of
values or a coarse range. Example (the snapshot test pins it to
`packages/server/tests/telemetry/payload.snapshot.json`):

```json
{
  "catalog_ids_allow_listed": [
    "fetch",
    "git"
  ],
  "client_family_buckets": {
    "claude-code": "1-10",
    "claude-web": "1-10",
    "codex": "0",
    "other": "0"
  },
  "daily_id": "5f0c5f0c5f0c5f0c5f0c5f0c5f0c5f0c",
  "error_kinds": {
    "error": "1-10",
    "timeout": "100+"
  },
  "health_counters": {
    "auto_fixes": "11-100",
    "expired_drafts": "0",
    "hallucinated_calls": "1-10",
    "zero_result_searches": "0"
  },
  "mode": "cloud",
  "modules": [
    "notes",
    "skills",
    "vault"
  ],
  "os_bucket": "linux",
  "ram_bucket": "2-4G",
  "version": "0.1.0"
}
```

| Field | Values | Source |
|---|---|---|
| `version` | release version | the running app |
| `os_bucket` | `linux`, `macos`, `windows`, `other` | Local mode: the host OS the installer passes (`SELFMCP_TELEMETRY_HOST_OS`); else the server's |
| `ram_bucket` | `<2G`, `2-4G`, `4-8G`, `8G+` | total memory |
| `mode` | `cloud`, `local` | deployment mode |
| `client_family_buckets` | per `claude-code`, `claude-web`, `codex`, `other`: `0`, `1-10`, `11-100`, `100+` | live client connections |
| `modules` | built-in module names only | registered modules; `telegram`/`mail` when installed |
| `error_kinds` | `error`, `denied`, `timeout`, `hallucinated`, `quarantined`, `vault_locked`, `upstream_down`, `maintenance` → range | tool calls of the last 24 h, eval runs excluded |
| `health_counters` | `hallucinated_calls`, `auto_fixes`, `zero_result_searches`, `expired_drafts` → range | last 24 h (`zero_result_searches` stays `0` until search records it) |
| `catalog_ids_allow_listed` | ids from the list below only | installed catalog connectors |
| `daily_id` | 128 random bits, new every UTC day | nothing else identifies a server |

**Published catalog allow-list** (the curated catalog in `catalog/connectors`; a test keeps
the two equal): `calculator`, `everything`, `fetch`, `filesystem`, `git`, `markitdown`,
`memory`, `sequential-thinking`, `sqlite`, `time`. Any other connector id, every
connector the owner added or wrote, client names outside the four families and error
kinds outside the list are dropped by the server (`build_payload`) and refused by the
collector (`parse_relay_body`).

**Never sent:** notes, files, messages, passwords, vault items, tool names or arguments,
names of the owner's connectors, the server's address or host name. The only lasting id is
the heartbeat's random `install_id`; the daily report never carries it, so a daily report
cannot be joined to a heartbeat or to another day.

## Collector

`packages/telemetry-relay` (`selfmcp-telemetry-collector`, image
`deploy/images/telemetry-collector.Dockerfile`, compose fragment
`deploy/cloud/compose.collector.yaml`). One Starlette process and one SQLite file.

- `POST /v1/heartbeat` (≤ 1,024 bytes) and `POST /v1/stats` (≤ 4,096 bytes),
  `content-type: application/json`. Anything that is not exactly the published shape is
  refused (`400`), larger bodies `413`, another type `415`, more than
  `SELFMCP_COLLECTOR_RATE_PER_HOUR` (default 240) requests from one address in an hour
  `429`. Accepted: `204`.
- **Once per id:** a heartbeat counts once per install id and UTC hour, a daily report
  once per daily id and UTC day; repeats answer `204` and change nothing.
- **No IP address is stored.** The address is used only by the rate limit, in memory, as
  an HMAC under a random per-process key, for the current hour. No access log, no
  headers kept, no country lookup (left out: it would need a bundled address database).
  The front proxy in front of it must not log these paths either.
- **What is stored and for how long:** per install: first and last day seen, last
  heartbeat time to the minute; one row per install and hour (35 days, for the online
  chart); one row per install and day with that day's buckets (400 days); raw daily reports
  90 days, then only aggregate counts per day, field and value.
- `GET /stats` is the owner's dashboard: installs total and new per day, active per day
  (DAU), 7 days (WAU), 30 days (MAU), online now (a heartbeat in the last 70 minutes) with
  a chart over 7 or 30 days, versions, modes, client families, connectors, calls and
  clients buckets, retention after 7 and 30 days, and the daily reports' OS, modules and
  catalog connectors. Off unless `SELFMCP_COLLECTOR_DASHBOARD_PROXY_SECRET` (the console's
  front proxy sends it in `x-selfmcp-dashboard-auth` after its own owner sign-in) or
  `SELFMCP_COLLECTOR_DASHBOARD_PASSWORD` (basic auth, user `owner`) is set.

## Relay (optional)

The same package also has a stateless forwarder, `selfmcp-telemetry-relay`, for a setup
where the collector sits behind a separate edge. The project's collector does not use it.

- `POST /v1/stats`, `content-type: application/json`, at most 4,096 bytes; anything that is
  not exactly the schema above is refused (`400`), larger bodies `413`. Accepted bodies
  are forwarded unchanged to the collector (`SELFMCP_RELAY_COLLECTOR_URL`) with only the
  `content-type` header; the answer is `204`.
- The relay never reads the client address: no access log, no proxy headers, no
  `forwarded-for`, nothing stored. `SELFMCP_RELAY_ALLOW_LIST` (required: the relay
  does not start without it) refuses catalog ids outside the published list at the edge
  as well; the collector URL must be https.
- Tests run it on `127.0.0.1` with a stand-in collector
  (`packages/telemetry-relay/tests/test_relay.py`).

## Published numbers

Whatever the project publishes from the dashboard is aggregate counts. A change to either
payload is a change to the wizard disclosure, the contract (`contracts.stats`), the
snapshots, the panel's statistics screen and this file, together.
