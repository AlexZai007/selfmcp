# 0008 — WS4 gateway and WS6 call log: M1 mechanics

Date: 2026-12-03. Status: implemented (M1), amended by 0014. Touches PLAN M1 WS4/WS6, ARCHITECTURE §4, §7.2, §12.1.

## Context
PLAN fixes what the gateway and call log must do, not several mechanics needed to build
them in parallel with the other workstreams.

## Decisions
1. **Owner-declared effects for remote upstreams.** A remote upstream has no curated YAML in
   M1, so `upstream add-remote` takes `--read/--write/--send GLOB` (stored in
   `upstream.config_json.effects`, same shape as ARCH §4.1 `effects:`). Undeclared = `send`;
   MCP annotations only raise (`readOnlyHint:false`/`destructiveHint` -> write,
   `openWorldHint` without `readOnlyHint` -> send). Secret slots: `--secret-slot TOOL:/ptr`.
2. **One SDK connection per call/list**, headers resolved per request (10 min cache). A
   separate long-lived connection per upstream listens for `tools/list_changed`
   (`subscriptions/listen` on 2026-07-28 servers, session notification on legacy ones) and
   re-syncs after every reconnect. Hourly re-list as the safety net.
3. **Jobs run in the process that received the call.** The in-flight call simply continues
   after the 25 s soft deadline (no procrastinate hop, which would re-execute the call);
   the result is stored scrubbed in `job`, readable from any process. A job still
   `running` past hard timeout + 60 s is reported as `timeout` (its process died).
4. **Builtin providers are synced by the gateway registry** at startup and on their
   `on_tools_changed` callback (upstream row kind `builtin`), so modules only call
   `ctx.add_builtin_provider`.
5. **`catalog_changed` is published by the registry** after any non-empty sync, in addition
   to whatever the catalog store does (events are version-based, duplicates are harmless).
6. **Outbox stub**: args and preview sealed with AES-GCM (key file
   `<data_dir>/secrets/outbox.key`, M2 moves it behind vaultd); args keep `$secret` refs,
   values are re-injected at execution. Approve is a compare-and-set `pending -> sending`, so
   a draft is never executed twice. `selfmcp outbox approve` executes in the CLI process.
7. **Call log**: rows buffered in memory and inserted in batches (1 s / 200 rows); bounded
   buffer (200k) drops oldest only if Postgres is down for long. `usage()` excludes eval
   runs and `denied`/`hallucinated` (ARCH §3.5). Partitions are ensured at startup and daily
   by an in-process loop (no procrastinate, so app start never depends on the job queue).
   Completed jobs and executed drafts do not add a second `tool_call` row (no double
   counting in pins); their outcome lives in `job` / `outbox`.
8. **`SELFMCP_<MOD>_STORE=auto|memory|postgres`** for calllog, outbox and gateway. `auto` =
   postgres, but with `SELFMCP_USE_FAKES=1` the modules provide nothing and the fakes fill
   the slots, so other workstreams' fake-based tests are unaffected.

## Not done in M1
Retention (365 d partition drop), expired-draft owner notification, job row GC, MCP progress
notifications, legacy SSE transport fallback.
