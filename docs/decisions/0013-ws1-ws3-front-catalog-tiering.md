# 0013 — WS1 MCP front and WS3 catalog/tiering: M1 mechanics

Date: 2026-12-03. Status: implemented (M1). Touches ARCH §3.1–§3.8, PLAN M1 WS1/WS3.

## Context
ARCH fixes what the front, catalog and tiering do; several mechanics were open, and one
(search in Postgres FTS) does not meet the RU quality bar on short queries.

## Decisions
1. **Search is an in-process index**, not Postgres FTS. Snowball RU/EN stems + concept
   expansion from `catalog/synonyms.yaml` (155 concepts, >=500 RU/EN pairs) + trigram
   fallback on names for typos. Rebuilt per catalog version (300 tools: ~2-9 ms/query).
   Reason: `tsvector` cannot bridge "видео" -> a tool that only says "Veo"/"sequence";
   concepts can. `tool_catalog.tsv` is still written for ad-hoc SQL.
2. **Tags and the capability map use only controlled-vocabulary labels** (the first word of
   each concept per language), plus namespace and counts. No upstream text reaches the map
   or instructions (prompt-injection surface). Lines match a strict regex; map <= 1000
   chars, smallest services dropped with a "(N more services, find them via search)" line.
3. **Names**: `<ns>__<tool>`; a builtin tool already prefixed `<ns>_` keeps its name
   (`notes_search`). Over 53 chars: abbreviate namespace, then words, then 6-hex hash.
4. **Effect**: undeclared = `send` (drafts), as in ADR 0008.
5. **Principal from token**: `AccessToken.claims["principal"]` (WS2), then
   `claims["selfmcp_principal"]`, then `verifier.principal_from_token(token)`.
6. **Call log from the front**: service tools, unknown names (`hallucinated`) and validation
   failures are recorded by the front with empty `args_hash`; dispatched calls are recorded
   by the gateway (exactly one row per call). `normalize` fixes ride on the `CallContext`
   (`normalize_fixes`, set by the front, read by the dispatcher) until WS0 adds the field.
   A service tool reached through `call_tool` is logged with `via=call_tool` and its fixes.
7. **Changed tool definitions stay active** in M1; definition pinning/quarantine is M3.
   A re-list only reactivates `gone` rows; `quarantined`/`changed` rows are never released
   or rewritten by a sync and do not turn `gone` (owner review stays in charge).
8. **Skills extension is not advertised** in M1; skills are listed in instructions and
   `get_skill` serves them.
9. **Legacy sessions are process-local**: with several workers, sticky routing on
   `Mcp-Session-Id` is required. Modern-era requests are stateless.
10. **Builtin providers** are synced by the gateway registry when present; the catalog
   module syncs them itself only without an `upstreams` slot.

11. **The catalog store owns `catalog_changed`** for every catalog write (sync, pins,
   manual pins), published after commit; in a process without a started `PgEventBus` (CLI)
   it opens one for the NOTIFY. Other callers (gateway registry) must not publish again.
12. **Pin publish throttle has slack**: a new pin set is published when
   `now - pins_published_at >= publish_interval_h - publish_slack_min` (24 h - 60 min by
   default), so a 04:00 job starting seconds earlier than the night before still publishes.
   Score-only updates bump `catalog_state.changed_at` (not the version, no event) so every
   process reloads scores.
13. **Thesaurus ships as package data**: `catalog/synonyms.yaml` is the file people edit;
   `selfmcp_server/catalog/synonyms.yaml` is a byte-identical copy (test-guarded) so wheels
   and the app image carry it. `SELFMCP_ENV=prod|fakevps` refuses to start without it.
14. **Listed schemas**: an upstream schema without `type` (or with `type` including
   `object`) is listed with `type: object` and its properties kept; argument coercion never
   touches a value that is already a valid string.

## Consequences
- ARCH §3.8 should say "in-process lexical index" instead of Postgres FTS (integrator).
- Adding a language or domain = editing `synonyms.yaml`, no code.
