# catalog (WS3, M4 WS-Catalog)

Purpose: the tool catalog (ARCH §3.2, §3.8, §4.4). Stable exposed names, RU/EN tags and
search, capability map, loose-name resolution; M4: curated entries, registry snapshot,
poisoning quarantine, definition pinning, bulk effects review, `catalog_annotate`, LLM
tagging and the semantic re-rank flag (ADR 0013, 0050, 0052).

Interface: slot `catalog` = `PgCatalogStore` (`MemoryCatalogStore` with `SELFMCP_USE_FAKES=1`),
both `CatalogBase` (`core.py`): `sync_upstream` -> `CatalogDiff` (bumps the version, map,
`catalog_changed`); `search`, `resolve` (F1), `get`, `active`, `capability_map`, pins.
Non-builtin upstreams (`kind=None` = guarded): a poisoning hit -> `quarantined`, a changed
`def_hash` -> `changed`; hidden until `release_tool()` (approval token for the row +
definition; quarantined: passkey only); `held()`, `hold_detail()`, `rescan()`, `on_hold` /
`on_release` (outside the lock; file / close the Inbox notice). Never re-released by sync.
M4 files: `poisoning.py` (rules; corpus `/catalog/poisoning/corpus.yaml`), `curated.py`
(`FileCuratedCatalog` over `/catalog/connectors`, `python -m ...curated check|resolve`),
`registry.py` (`import_snapshot`, offline/HTTP sources, `PgRegistrySnapshots`),
`effects.py` (`PgEffectsReview`, panel route `add_panel_routes`), `annotate.py`
(`AnnotateProvider`, `PgAnnotations`), `tagger.py` (`HttpTagger`, `tag_upstream`),
`semantic.py` (`SemanticSettings`, `HttpEmbedder`, `rerank`).
M1 files: `synonyms.py` + `/catalog/synonyms.yaml` (thesaurus; packaged copy must match),
`tags.py`, `search.py`, `capability_map.py`, `purpose.py`, `defhash.py`, `fixtures.py`.
Settings: `SELFMCP_CATALOG_*`, `SELFMCP_REGISTRY_*` (off by default), `SELFMCP_SEMANTIC_*`.
Not wired yet (ADR 0052 "Not done"): Inbox for held tools, annotate provider, registry job,
curated tags on sync, `rerank` in `search`.

Test: `uv run pytest packages/server/tests/catalog -q` (`-m perf` for p95 < 50 ms); Postgres
cases need `SELFMCP_TEST_DATABASE_URL=postgresql://selfmcp:selfmcp@127.0.0.1:55432/selfmcp`;
M4 acceptance: `uv run pytest tests/integration/catalog -m m4 -q`.
