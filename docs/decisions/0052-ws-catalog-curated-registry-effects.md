# 0052 — WS-Catalog: curated entries, registry snapshot, poisoning quarantine, bulk effects, `catalog_annotate`, tagging, embedder flag

Date: 2026-12-03. Status: accepted (done locally, not integrated); #1, #2, #4, #5, #7
amended by [ADR 0058](0058-ws-catalog-review-fixes.md). Implements the WS-Catalog
part of PLAN M4 (plus the LLM tagging and embedder items assigned to it). Reads ADR 0003,
0004, 0020 (#2, #3, #9, #12), 0049, 0050. Touches ARCH §3.8, §4.4, §4.4a, §4.10, §4.14,
§22 D6.

## Context
ADR 0050 fixed the seams (`contracts.curated`, `contracts.semantic`, migration 0007, fakes).
This workstream fills them. Constraints: no network, no paid model calls (B3), no model
weights (B2), no downloads of real packages without the owner (ADR 0050 "Not done").

## Decisions
1. **Ten curated entries** in `catalog/connectors/` (filesystem, memory, sequential-thinking,
   everything, time, git, sqlite, fetch, markitdown, calculator): public npm/PyPI MCP servers,
   all `read`/`write` (no curated sender yet), `run.limits.memory_mb` 160, no egress except
   `fetch` (one owner-named host). `selfmcp_server.catalog.curated.FileCuratedCatalog`
   loads them and leaves out (and names) any entry whose three files disagree: ids, lock vs
   `source.identifier`/`version`, record effect vs manifest `effects` per tool, globs that
   match no listed tool, `tool_hints` for unlisted tools, tag template, poisoning scan of our
   own text, `server.json` round trip vs `server_json_lossless`. Pins: sha256 of the lock
   file (npm/PyPI), digest (OCI), URL hash (remote); `release_json()` gives the two
   `ReleaseDigests` tables. `python -m selfmcp_server.catalog.curated check [--strict]`
   (`--digests` implies `--strict` and writes nothing while a problem is left, ADR 0058).
2. **Locks are `selfmcp.lock/v1` files** (`ecosystem`, `package`, `version`, `resolved`,
   `files`): `files` holds exactly what `InstallSpec.files` accepts (`package-lock.json`
   with an integrity hash for every package, or `requirements.txt` with `--hash` on every
   line). The shipped ten are **unresolved stubs** (exact pin, no tree): resolving needs the
   public registries. `curated resolve` does it owner-side (`npm install
   --package-lock-only --ignore-scripts`, `uv pip compile --generate-hashes`); `--strict`
   (release builds) refuses unresolved locks and records without `reviewed_at`. Tool lists
   and versions come from the projects' documentation; `reviewed_at` stays empty until they
   are checked against the pinned artifacts (with WS-Sources' vendored packages).
3. **`server.json` export is checked per entry**: nine round-trip losslessly (the catalog's
   `source.lock` has no `server.json` field and is not counted); `fetch` is recorded lossy
   (its `site` config is used only as an egress host).
4. **Poisoning scan** (`catalog/poisoning.py`) over name, description and every schema
   string (keys, enums, defaults, `pattern`/`$id`/`$ref`, annotations; too deep = finding,
   ADR 0058): rules `override`, `conceal`,
   `role_markup`, `secret_path`, `exfiltrate`, `cross_tool`, `urgency`, hub tool names,
   identifier-shaped tool names of *other* upstreams, hidden Unicode, mixed-script words
   (look-alike letters are folded before matching). The reason stored/shown is rule names
   only. Corpus `catalog/poisoning/corpus.yaml`: 51 poisoned (EN+RU) and 25 clean
   real-world-shaped descriptions; every rule must fire and no clean text may.
5. **Quarantine + definition pinning in the catalog store** (`plan_sync`): for every
   upstream whose row kind is not `builtin`, a scan hit on connect or change sets
   `quarantined`; a changed `def_hash` sets `changed`. Both are hidden from search and
   calls (the dispatcher already refuses non-active rows) and stay held across re-lists until
   `release_tool(exposed_name)`. Held tools are reported through `CatalogBase.on_hold`.
   The upstream row's kind decides; an unknown upstream without `kind` is guarded (ADR
   0058). Releasing a `quarantined` tool needs a passkey approval.
6. **Registry snapshot import** (`catalog/registry.py`): `import_snapshot(source, store)`
   with `OfflineRegistrySource` (vendored file `tests/fixtures/registry/snapshot.json`,
   synthetic) or `HttpRegistrySource` (client supplied by the app, through the egress
   helper). Caps: 50,000 entries, 64 KiB per document (skipped, counted), cursor loops end
   the run. Failure = `failed` snapshot with a code + one deduped Inbox notice
   (`registry.snapshot`); the previous `complete` snapshot stays current. Three complete
   snapshots are kept (public data cache). `PgRegistrySnapshots.by_identifier` uses the GIN
   index. Off by default (`SELFMCP_REGISTRY_ENABLED`).
7. **Bulk effects review** (`catalog/effects.py`): `PgEffectsReview.propose` (+ from MCP
   `readOnlyHint`), `pending`, `preview`, `apply`. All or none in one transaction; any
   lowering needs a **passkey** `ApprovalToken` for `connector.update` on
   `effects:bulk:<hash of the planned changes>` (ADR 0058), consumed by the review. The panel route
   `POST /panel/inbox/effects/bulk` (`add_panel_routes`) applies raisings at once and parks
   lowerings behind the confirm page (`require_passkey`, `consume=False`).
8. **`catalog_annotate`** (`catalog/annotate.py`, provider `builtin_catalog`, effect
   `write`, scope `tools`): one call = summary words of a service or tags of one tool; word
   template + poisoning scan; refuses builtin upstreams and curated rows; 30 per principal
   per hour; previous value in `previous_json`; `revert` restores it only if nothing newer
   replaced it. The reply never echoes the submitted words.
9. **LLM tagging** (`catalog/tagger.py`): `HttpTagger` for Anthropic Messages / OpenAI Chat
   Completions over `httpx`; model id from config, key from a getter (vault), daily request
   budget; tool text goes as one JSON data message; the answer passes `check_tag_result`.
   `tag_upstream` replaces only `offline`/`llm` tags. Tested with `FakeTagger` and
   `httpx.MockTransport`; no real run (B3).
10. **Embedder behind a flag; the decision stays with WS-V #8 (B2).** `selfmcp_embedder`
    gains `runtime.py` (`OnnxE5Runtime` imports the `model` extra only when built;
    `HashRuntime` for tests) and `server.py` (`/embed`, `/status`, one computation at a
    time, a concurrent request gets `busy`). App side `catalog/semantic.py`:
    `SemanticSettings` (`SELFMCP_SEMANTIC_{ENABLED,FITS_2GB,HOST_RAM_MB,URL,BUDGET_MS}`),
    `semantic_state` (= `semantic_enabled`: unmeasured 2 GB hosts stay lexical),
    `HttpEmbedder`, `rerank` (lexical top 50 re-scored by `SearchWeights`, lexical order on
    any embedder problem or timeout). Whether the process ships on by default for 3 GB+ hosts
    and which weights are downloaded is not decided here.

## Why
The catalog is the only place trust `curated` comes from, so it checks itself as strictly
as it checks strangers, and every check runs offline in CI. Unresolved locks are honest:
fake hashes would pass a format check and fail at install. Quarantine by rule names keeps
upstream text away from the owner's and the model's instructions.

## Not done (open)
- Real npm/PyPI artifacts: locks unresolved, tool lists unverified, "install and run
  read-only under 160 MB" proven only up to the registry (trust `curated`, limits); the run
  waits for WS-Sources' vendored packages (needs the owner's OK to download).
- Wiring (shared files, listed for the integrator): catalog `on_hold` -> Inbox; panel
  screen for held tools and the bulk form; `AnnotateProvider` registration; periodic
  registry job in the worker; curated tags applied on sync of a curated instance; search
  calling `rerank`; `selfmcp-embedder` as a server dependency; embedder compose service.
- Real model runs: tagging (B3), embedder RAM fit (B2). Live Telegram/mail: B5, untouched.
