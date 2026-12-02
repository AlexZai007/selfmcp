# 0016 — M1 integration: shared changes and wiring

Date: 2026-12-03. Status: implemented (M1 integration). Touches PLAN M1 Status,
ARCHITECTURE §3.5, §3.8, §4.1, §4.2, §4.3, §4.5, §4.6, §5.3, §12.1, §13.4.

## Context
All M1 workstreams landed in parallel and each listed changes it needed in files it did not
own (contracts, dependencies, other workstreams' modules, ARCHITECTURE). Three review ADRs
were also written under the same number 0013.

## Decisions
1. **`CallContext.normalize_fixes: list[str]`** is a real contract field (default empty).
   The front sets it for `call_tool` auto-fixes; the dispatcher copies it to the call log.
   The untyped attribute and `getattr` fallbacks are gone.
2. **The dispatcher enforces scope presets.** Before secrets, drafts or calls it runs
   `auth.scopes.principal_allows(principal, entry.effect, entry.namespace)` instead of
   "owner only". A read-only principal can call read tools and gets `denied` /
   `insufficient_scope` for write, send and unclassified tools; no draft is created.
3. **One publisher of `catalog_changed`.** The catalog store publishes on every catalog
   write (ADR 0013 §11). Stores mark this with `publishes_catalog_changed = True`; the
   gateway registry publishes only for stores without it (test stubs), so a sync sends
   `list_changed` once.
4. **`httpx2` is a direct dependency** of `selfmcp-server` and `selfmcp-eval` (both import
   it; it used to come in only through `mcp`). `uv.lock` updated.
5. **ADR numbers.** 0013 stays the WS1/WS3 record; the WS4/WS6 review record is 0014 and
   the WS7 review record is 0015. References were updated.
6. **Not changed** (recorded so nobody redoes it): the thesaurus ships in the wheel, so the
   app Dockerfile needs no `COPY catalog`; `selfmcp_server.modules` stays a namespace
   package; uvicorn `forwarded_allow_ips` is not set because WS2 resolves the client IP
   from `SELFMCP_AUTH_TRUSTED_PROXIES` itself; the legacy MCP session store is per process,
   so more than one web worker needs sticky routing on `Mcp-Session-Id` (M1 runs one).

## Why
Each change removes a gap that only shows when modules run together: fixes missing from
the call log, a consent choice ("Read-only") that did nothing, and double client refreshes
on every catalog change.
