# catalog (WS3)

Purpose: the tool catalog (ARCH §3.2, §3.8). Stores every upstream tool under a stable
exposed name, derives tags, keeps the capability map, searches in RU/EN, resolves loose names.

Interface: slot `catalog` = `PgCatalogStore` (`MemoryCatalogStore` with `SELFMCP_USE_FAKES=1`),
both `CatalogBase` (`core.py`):
- `sync_upstream(upstream_id, ns, tools, kind=)` -> `CatalogDiff`; bumps `catalog_state.version`,
  regenerates the map and publishes `catalog_changed` only when something changed.
- `search(query, upstream=, limit=, principal=)`, `resolve(raw, principal=)` (exact ->
  prefix/dotted -> case -> native -> fuzzy, else candidates; repairs only onto tools the
  principal may see, F1), `get`, `active`, `capability_map`, `version`.
- `apply_pins`, `set_manual_pin`, `scores` (used by tiering).
Files: `synonyms.py` + `/catalog/synonyms.yaml` (concept thesaurus, RU/EN, >=500 pairs),
`tags.py` (stemming, tags = vocabulary labels only), `search.py` (in-process index),
`capability_map.py` (template-only map, <=1000 chars), `purpose.py`, `defhash.py`,
`fixtures.py` (300-tool synthetic catalog with traps), `store.py`, `memory.py`.
Builtin providers are synced by the gateway registry; this module does it only when no
`upstreams` slot exists. Settings: `SELFMCP_CATALOG_*`; synonyms path
`SELFMCP_CATALOG_SYNONYMS_PATH` (default: packaged copy of repo `catalog/synonyms.yaml`; edit
the repo file and copy it into this folder, a test checks they match; prod/fakevps refuse
to start without it). Re-sync never releases `quarantined`/`changed` rows and never lowers
`sensitive_output` (M3, ADR 0041: needs `msg:read`, taints the session).
Design notes: `docs/decisions/0013-ws1-ws3-front-catalog-tiering.md`.

Test: `uv run pytest packages/server/tests/catalog -q` (memory; `-m perf` for p95 < 50 ms);
Postgres cases run with `SELFMCP_TEST_DATABASE_URL=postgresql://selfmcp:selfmcp@127.0.0.1:55432/selfmcp`.
