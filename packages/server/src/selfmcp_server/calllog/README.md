# calllog (WS6)

Purpose: the tool call log (ARCH §12.1). Never stores arguments, only
`args_hash = HMAC-SHA256(key, canonical JSON of args with $secret refs)`.

Interface: slot `calllog` = `PgCallLog` (`record()` non-blocking, batched 1 s / 200 rows;
`usage(since)` -> exposed name -> call times, eval runs and denied/hallucinated excluded;
`flush()`, `start()`, `stop()`). `args_hasher(settings)` gives the shared hasher (key from
`SELFMCP_CALLLOG_HMAC_KEY` or `<data_dir>/secrets/calllog.key`, created 0600).
Every string field is scrubbed (`selfmcp_core.scrub`) and made Postgres-safe (`pgsafe.py`:
NUL replaced, `tool`/`error_code` capped at 200) before insert. A row Postgres still refuses
(SQLSTATE 22/23) is dropped and counted (`rejected`); connection errors keep rows queued.
Each row gets a `write_key` when recorded; the insert skips a stored `(ts, write_key)`, so
a batch re-queued after its commit is not written twice (ADR 0073).
Monthly `tool_call` partitions are created ahead at startup and daily.
Settings: `SELFMCP_CALLLOG_*` (`settings.py`). With `SELFMCP_USE_FAKES=1` the fake is used.

CLI: `selfmcp stats --since 7d [--limit N] [--include-eval] [--json]` (top tools, errors,
p50/p95 by client family); `selfmcp calllog ensure-partitions`.

Test: `uv run pytest packages/server/tests/calllog -q`; DB tests (10k-row load, planted-value
scan of every table, usage, stats CLI) need `SELFMCP_TEST_DATABASE_URL` (see gateway README).
