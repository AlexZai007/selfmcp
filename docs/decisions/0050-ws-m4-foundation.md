# 0050 — M4 foundation: catalog, semantic, skills, files and scaffold contracts, migration 0007, dependency lock

Date: 2026-12-03. Status: accepted (done locally). Implements the "Interfaces" line of PLAN
M4. Touches ARCH §2, §3.8, §4.4, §4.12, §4.14, §5.3, §8.1, §8.4, §9, §16, §22 D6. Reads
ADR 0003, 0004, 0020 (#3, #9, #12, #14, #15, #36, #38), 0040, 0049.

## Context
M4 is built by parallel workstreams (catalog, search, skills/profile, files/notes, scaffold,
sources). Only this workstream may edit contracts, migrations, `pyproject.toml` and
`uv.lock`, so the seams, fakes, tables and dependencies land first. Real model runs are
owner-blocked: the embedder's RAM fit is measured on the B2 VPS and LLM tagging spends the
owner's key (B3); live Telegram/mail needs a real account (B5).

## Decisions
1. **A curated entry is three files** in `catalog/connectors/`: `<id>.yaml` (manifest; trust
   `curated` still comes only from the path + release digests, ADR 0020 #2), `<id>.lock`
   (npm/PyPI only) and `<id>.catalog.yaml`, loaded into `contracts.curated.CuratedEntry`
   (expected tools, effect per tool, pre-generated tags, summary words, artifact pin,
   `server_json_lossless`). `validate_curated_entry` is the shared rule; `git`/`local`
   sources are not curated in alpha. `CuratedCatalog.release_digests()` feeds
   `ReleaseDigests.catalog`/`catalog_manifests`.
2. **Tags are words only, checked by one template** (`validate_tags`): lowercase, 1–3 words,
   EN `[a-z0-9]`, RU Cyrillic, ≤ 40 chars, 4–8 per language per tool; summary words
   `validate_summary_words`. Every source (curated, LLM, installing agent,
   `catalog_annotate`) passes it. Provenance is stored (`tool_catalog.tags_source`,
   `tags_reviewed`): only `curated` counts as reviewed, others get half weight (#3).
3. **The registry snapshot is data, never instructions.** `RegistrySource.page(cursor)`
   (worker job through the egress helper; never from a model-channel call, #12) fills
   `RegistrySnapshots` (`registry_snapshot`, `registry_entry` with `identifiers` for offline
   lookups, GIN index). `current()` is the newest `complete` snapshot, so a failed run never
   replaces a good one; `docs()` is what `InferCatalog.snapshot` takes. Caps: 50,000 entries,
   64 KiB per document.
4. **Bulk effects review.** `EffectsReview.apply([EffectDecision(connector, glob, effect |
   "accept")])` is all-or-none; any lowering (`is_lowering`, send > write > read) needs an
   approval token for `connector.update` on `effects:bulk:<hash>` (the M3 per-connector
   accept stays as it is). Raising needs nothing. Proposals live in
   `tool_catalog.effect_proposed(_source)`.
5. **`catalog_annotate` is reversible data** (`catalog_annotation`, no FK so history outlives
   the instance; `previous_json` for revert). It never overrides curated tags. Scope `tools`.
6. **Embedder = separate process with a fixed wire schema** (`packages/embedder`, new
   workspace member; `selfmcp_embedder.wire`). The model runtime (`onnxruntime`,
   `tokenizers`, `numpy`) is the `model` extra: locked, but not installed by
   `uv sync --all-packages`, the app image or CI; no weights are shipped or downloaded by
   tests. `semantic_enabled(host_ram_mb, fits_2gb, override)` encodes ARCH §22 D6 with
   `fits_2gb=None` (B2 not run) read as "does not fit". `SearchWeights.score` moves the
   cosine weight to lexical when vectors are missing, so the scale does not change.
7. **LLM tagging over plain `httpx`** (no provider SDK): `Tagger.tag(TagRequest) ->
   TagResult`; `TaggerConfig` names provider, model id (from config) and the vault ref of
   the owner key. Output is untrusted: `check_tag_result` keeps only asked-for tools with
   valid tags and rejects bad summaries. Tests use `FakeTagger` (`ok`/`garbage`/`no_key`);
   no test may call a paid API.
8. **Skills and profile.** `Skill` (front matter: name per the Agent Skills shape,
   description ≤ 1,024, one-line trigger ≤ 160, `applies`, `hide_when_not_applicable`);
   names `profile`, `overview`, `catalog` reserved. `skill_listed` is the one hiding rule:
   only `does_not_apply` + opt-in hides, `unknown` never hides, `get_skill` always works.
   `applicability_line` is core-written. `ProfileStore` extends the M1 `ProfileSource`
   (kept for callers) with `full()`/`write()`; `extract_summary` implements ARCH §9.
9. **Files store.** Table `file`; ids `f_…` (`ids.file_id`). Signed URLs
   `/files/<id>?e=&d=&s=` (HMAC-SHA256 over id, expiry and disposition; 24 h default, 7 d
   cap); any MIME outside a small allow-list is served as `attachment`, so HTML/SVG never
   renders on the panel origin. GC removes expired unsaved files after 30 days (server
   data, not user documents).
10. **Owner git remote.** New scope `git`, only alone (like `device:facts`), never implied
    by `mcp`. Pre-receive rules: only `refs/heads/main`, no delete, fast-forward only,
    `.selfmcp/**`, `.git*` metadata, symlinks and gitlinks refused, blob ≤ 5 MiB, push
    ≤ 50 MiB. Notes viewer renders with `markdown-it-py` (raw HTML off) then `nh3`.
11. **Scaffold tools as data** (`SCAFFOLD_TOOLS`): `connectors_scaffold`/`write_file`/`test`
    are `write`, `connectors_install` is `send` (always a draft); under taint writes count
    as `send` (`scaffold_effect`, #15). Limits: name `^[a-z][a-z0-9-]{1,31}$`, 256 KiB per
    file, 5 MiB / 200 files per project, test 120 s / 256 MB / 10 runs per hour per
    connection (persisted in `scaffold_test_run`). For `ai` sources: no Dockerfile/
    Containerfile, no `.npmrc`, `setup.py`, `binding.gyp`, no npm install hooks.
12. **Sources.** `M4_LAUNCHERS` (`pnpm dlx`, `bunx` → npm; `pipx run` → pypi) extend the
    closed grammar. Third-party OCI registries need `registry.allow` (approved hosts in
    `oci_registry_allow`; `ghcr.io` mirror stays default). Dockerfile builds need the new
    `connector.build` approval and are refused for `ai` sources.
13. **Migration 0007, expand-only**: tables `registry_snapshot`, `registry_entry`,
    `catalog_annotation`, `file`, `scaffold_project`, `scaffold_test_run`,
    `oci_registry_allow`; columns `tool_catalog.{tags_source, tags_reviewed,
    effect_proposed, effect_proposed_source, effect_reviewed_at, effect_reviewed_by,
    embedding_model, embedded_at}`, `upstream.{summary_words, summary_source}`. Existing
    rows: tags `offline`/unreviewed, nothing proposed. Skills and profile stay on disk.
14. **Inbox topics** `catalog.effects`, `registry.snapshot`, `scaffold.install` (with panel
    strings). **Markers**: `m4`, `curated`, `semantic`, `skills`, `files`, `scaffold`,
    `live`; `live` tests are skipped unless `SELFMCP_LIVE=1` (B5), in CI and `ci-local` too.
15. **Dependencies, locked once for M4**: server `markdown-it-py`, `nh3`; workspace member
    `selfmcp-embedder` (`starlette`, `uvicorn`, `httpx`; extra `model`). **Not added:**
    provider SDKs (`anthropic`, `openai`: `httpx` suffices and keeps tests on a fake
    transport), BuildKit Python clients (`buildctl` in the orchestrator image is WS-Sources),
    a front-matter library (`pyyaml` is present).

## What others consume
| Workstream | Uses |
|---|---|
| WS-Catalog (curated ≥ 10, registry import, effects bulk, poisoning corpus, `catalog_annotate`) | `contracts.curated` (all), tables `registry_*`, `catalog_annotation`, new `tool_catalog`/`upstream` columns, Inbox `catalog.effects`/`registry.snapshot`, `TOOL_SCOPES["catalog_annotate"]`, `FakeCuratedCatalog`, `FakeRegistrySource`, `FakeRegistrySnapshots`, `FakeEffectsReview`, `FakeAnnotations`, `curated_entry()` |
| WS-Search (embedder process, re-ranker, LLM tagging) | `contracts.semantic`, `selfmcp_embedder.wire`, `tool_catalog.{embedding, embedding_model, embedded_at, tags_source}`, `FakeEmbedder`, `FakeTagger`; real runs B2/B3 |
| WS-Skills (skills + profile modules, prompts, `self://profile`, `get_skill`) | `contracts.skills`, `ApplicabilityChecker`, `EventTopic "prompts_changed"`, `FakeSkillStore` (`FakeServices.skills` shares `applicability`), `FakeProfileStore` |
| WS-Files (files store + GC, notes viewer, `/git/notes.git`) | `contracts.files`, `contracts.notes_git`, scope `git`, table `file`, `ids.file_id`, `markdown-it-py` + `nh3`, `FakeFileStore`, `FakePreReceive` |
| WS-Scaffold (`connectors_*` tools, `selfmcp connector push`) | `contracts.scaffold` tools/limits/validators, `scaffold_effect`, `TaintReason "scaffold_write"`, tables `scaffold_project`/`scaffold_test_run`, Inbox `scaffold.install`, `FakeScaffold`, `FakeSandbox` |
| WS-Sources (Dockerfile builds, third-party OCI, `pnpm dlx`/`bunx`/`pipx`, 10 real packages) | `M4_LAUNCHERS`, `oci_registry`, `registry_allowed`, `BuildRequest`/`ImageBuilder`, approvals `connector.build`/`registry.allow`, `oci_registry_allow`, `FakeImageBuilder` |
| All | `FakeServices.build()` carries every M4 fake; marker `m4`; `tests/integration -m m4` is in `make ci-local` and CI |

## Not done here
Every implementation: the catalog loader and entries, the snapshot job, the panel bulk
review screen, the embedder server/runner/client, the tagger, the skills/profile modules
and their MCP surfaces, the files module and route, the notes viewer, the git remote, the
scaffold tools, the build path and the inference of the M4 launchers. Live Telegram/mail
on a real account is skipped (B5): no `live` test runs anywhere until the owner sets
`SELFMCP_LIVE=1` with a test account. The "10 real npm/PyPI packages" check (ADR 0020 #9)
downloads public packages once to vendor them; WS-Sources must ask before doing so.

## Results (dev Mac, 2026-12-03)
| Command | Result |
|---|---|
| `uv run ruff check .` | ok |
| `uv run mypy packages` | ok, 304 files (fakes proven against the protocols under `TYPE_CHECKING`) |
| `uv run python tools/check_licenses.py` | ok |
| `SELFMCP_REQUIRE_DB=1 … uv run pytest packages connectors -q` | 2698 passed, 5 skipped |
| `uv run pytest packages -q -m m4` | see below |
| `selfmcp db upgrade` + `selfmcp db check` (fresh DB) | clean at `0007_m4_catalog_content` |
| `make ci-local` | see below |
