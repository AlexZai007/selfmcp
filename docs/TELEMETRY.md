# Minimal usage statistics

What a SelfMCP server sends to the project, when, how to turn it off, and what happens to
it after it leaves the server. Requirement: REQUIREMENTS "Analytics" (on by default,
opt-out, disclosed at install). Design: ARCHITECTURE §12.2 (S23, §22 D5), ADR 0074 #6,
ADR 0075.

## When anything is sent

All three must hold, or nothing is gathered, stored or sent:

1. **The install wizard asked and the owner left it on.** The choice is made on the
   wizard's statistics page, which shows the text below (`selfmcp_installer.wizard.
   statistics.DISCLOSURE`). Before that choice nothing is sent, even though the default is
   on.
2. **`SELFMCP_TELEMETRY` is not `0`.** Setting `SELFMCP_TELEMETRY=0` in the server's
   environment turns statistics off for good, whatever the wizard said.
3. **An endpoint is configured** (`SELFMCP_TELEMETRY_ENDPOINT`, https in prod: the server
   refuses to start with a plain-http, credential- or query-carrying one). No relay is hosted yet
   (ADR 0002 Q4, PLAN B8), so today no server sends anything.

At most **one payload per UTC day**. The exact bytes are stored first (table
`stats_report`), then sent; a failed send is retried with the same bytes (up to 5 times
that day). `selfmcp telemetry last` prints the last stored payload exactly as sent (the
panel shows the same); `selfmcp telemetry show` prints what today's payload would be,
without storing or sending it. Several server processes never send twice: one Postgres
advisory lock covers each daily send (ADR 0080 #6).

**Moving to another server** (`selfmcp export` / `selfmcp import`): the owner's choice
travels in the archive, because the new server's wizard does not ask again once the owner
exists. An opt-out on either server wins; otherwise a yes on either stands; if neither
was ever asked, nothing is sent (ADR 0080 #7). `SELFMCP_TELEMETRY=0` on the new server
still turns it off.

## The payload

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
relay (`parse_relay_body`).

**Never sent:** notes, files, messages, passwords, vault items, tool names or arguments,
names of the owner's connectors, the server's address or host name, any lasting id.

## Relay

`packages/telemetry-relay` (`selfmcp-telemetry-relay`): a stateless Starlette app.

- `POST /v1/stats`, `content-type: application/json`, at most 4,096 bytes; anything that is
  not exactly the schema above is refused (`400`), larger bodies `413`. Accepted bodies
  are forwarded unchanged to the collector (`SELFMCP_RELAY_COLLECTOR_URL`) with only the
  `content-type` header; the answer is `204`.
- The relay never reads the client address: no access log, no proxy headers, no
  `forwarded-for`, nothing stored. `SELFMCP_RELAY_ALLOW_LIST` (required: the relay
  does not start without it) refuses catalog ids outside the published list at the edge
  as well; the collector URL must be https.
- Tests run it on `127.0.0.1` with a stand-in collector
  (`packages/telemetry-relay/tests/test_relay.py`); nothing is hosted.

## Collector and retention

Owner-blocked: who hosts the relay and the collector is ADR 0002 Q4 (B8). Whoever does
must keep to this:

- The collector receives only relay-forwarded bodies; it stores them as they are, keyed by
  the day they arrived, with no address and no header beyond `content-type`.
- **Retention: raw payloads 90 days**, then only aggregate counts per day (per version,
  mode, bucket, module, error kind, allow-listed connector) are kept.
- `daily_id` is used only to count one server once per day; it is never joined across days
  (it cannot be: a new id every day).
- Published aggregates and this file change together; a change to the payload is a change
  to the wizard disclosure, the contract (`contracts.stats`), the snapshot and this file.
