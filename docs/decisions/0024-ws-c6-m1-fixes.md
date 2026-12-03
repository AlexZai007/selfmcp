# 0024 — WS-C6: M1 findings F1–F12 and `make ci-local`

Status: accepted (M2a, 2026-12-03). Context: PLAN "M1 open findings", ARCH §3.4–§3.5,
§4.12, §5.3, §5.5–§5.7, ADR 0018, ADR 0020 #1/#3/#12/#28.

## Decisions

1. **One visibility gate (F1).** `tiering/visibility.py::can_see(principal, entry)` =
   `principal_allows` (the call-time gate) + the connection's upstream allow-list + no
   reserved `__*` tools. `tools/list`, direct-name routing, `search_tools`, `get_tool`,
   capability map, `self://catalog`, `overview`, `status` and unknown-name hints all use
   it. The view cache key adds `view_key(principal)` (hash of kind, scopes, allow-list).
   The front checks `can_see` **before** argument validation, so a guessed name of a
   hidden tool never returns its schema; a fuzzy/native match onto a hidden tool is
   reported as unknown, an exact name as `insufficient_scope` — the same in `get_tool`,
   `call_tool` and direct calls. `CatalogBase.resolve(raw, principal=)` matches the exact
   name over all tools but runs every repair step over visible tools only, so a typo
   finds the visible tool even when a hidden one is closer. The dispatcher gates again
   with the same `can_see` (defence in depth, incl. allow-list and `__*`).
   `FrontServer.catalog_markdown(principal)` takes the principal as a required argument.
2. **`vault:use` (F2)** is checked after the effect gate and before slot checks, drafts
   and the resolver. `mcp` implies it; guests never have it.
3. **One web worker (F3).** `check_process_model()` runs when the dispatcher is built:
   `SELFMCP_WEB_WORKERS > 1` without `SELFMCP_STICKY_SESSIONS=1` refuses to start.
   A graceful shutdown stores cancelled jobs as `interrupted`. After a crash the row is
   left `running`; it is marked **lazily**: a `running` job created before this process
   booted (same clock as the job rows) becomes `interrupted` when `status(job_id)` reads
   it (one write, idempotent). No boot sweep: it would need a store query no other code
   needs, and the answer the client sees is the same.
4. **A3/A4 required in M1 (F4)**: `discovery_vs_baseline_pp >= -10` (needs `--arm both`)
   and `live_update_rate >= 1.0` on every compact-mode group. The A4 check names no
   client on purpose: a run without a compact-mode client (e.g. claude-code only) has no
   A4 data and fails, instead of reporting `n/a`. The alpha file is unchanged.
5. **`make ci-local` (F5)** = `tools/ci_local.sh`, a superset of `make ci`: lint, mypy,
   licences, static checks, compose.test up (incl. `--profile registries`), `db upgrade`
   + `db check`, `pytest packages connectors` with `SELFMCP_REQUIRE_DB=1` natively and in
   `python:3.12-bookworm` (read-only source mount, venv and caches inside the container /
   `build/ci-local/linux-cache`, the host's test DB via `host.docker.internal`),
   integration `-m "m1 or m2a"`. Every step runs; logs + `summary.txt` in
   `build/ci-local/`; it always prints `Windows: not run (B1/B7)`. Only the compose
   services ci-local started are stopped afterwards.
6. **Cold start (F6)** = built-in notes tools + manifest `cold_start_pin` hints from the
   `connectors` slot (`ColdStartHintSource`), honoured for `first_party`/`curated` only,
   max 2 per instance. `tests/static/test_no_service_names.py` scans the ADR 0020 #1
   directories for `telegram|tg_|mail_|imap|smtp`; the only exemptions are the search
   thesaurus and the synthetic test catalog (data, not behaviour), and an exemption that
   disappears fails the test.
7. **Note permission subjects (F9, IMP-2)**: verified family (owner only),
   `connection:<uuid>`, `owner`, `guest:<uuid>`. Labels, `other`, `device:*` and unknown
   words are rejected when the file loads, so an M1 file that used a label fails closed
   (deny-all, the existing parse-error path) instead of silently matching nothing.
8. **`connect` (F12)** takes up to 4,000 characters (catalog id, URL, command, config
   snippet) and hands it to the `connectors` slot's `connect(text, principal, reason,
   channel="model")`, which does offline inference and returns a core-templated
   `ConnectOutcome`; the front never echoes the pasted text. Guests get `not_available`.
   Without a connector service the M1 answer remains (connected namespaces only).
9. **Device snapshot (F8)**: the front reads `CallContext.device` by `principal.device_id`
   from the `devices` slot; a revoked device or one of another principal is never attached.

## Not done here (other owners)
F7 (provider kinds, `add-remote` alias) → WS-C3/gateway; F10 (overview identity block,
commit author) and F11 → WS-C5/WS-C0. Shared changes are listed in the WS-C6 report.
