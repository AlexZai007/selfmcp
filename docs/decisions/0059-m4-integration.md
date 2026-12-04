# 0059 — M4 integration: content and scaffold in the default app, held tools reach the owner

Date: 2026-12-04. Status: accepted (integrated locally; M4 closed locally by
[ADR 0060](0060-m4-close.md), which reran everything below after the disk was freed). Closes the "shared
changes" lists of [ADR 0051](0051-ws-carry-m3-review-minors.md),
[0052](0052-ws-catalog-curated-registry-effects.md) /
[0058](0058-ws-catalog-review-fixes.md),
[0053](0053-ws-content-skills-profile-files-notes-git.md) and
[0057](0057-ws-scaffold-build-sources.md) as far as listed below. Touches ARCH §4.4,
§4.12, §8.1, §8.4.

## Context
The M4 workstreams (Catalog, Content, Scaffold+Build, Carry) were built and reviewed
apart on one working tree. Each left wiring in shared files to the integrator: module
order, service slots, the image, panel screens, and a path for the owner to release a
tool the catalog put on hold (until now a held tool had no way back). ADR numbers
0054–0056 stay unused: the workstreams skipped them while running in parallel.

## Decisions
1. **Default modules.** `modules.skills`, `modules.profile`, `modules.files` register after
   `modules.notes` and before `approvals`/`mcp_front`; `modules.notes_web` after `panel`
   (it reuses the panel session and the notes lock). `connectors.scaffold` was already
   added by WS-Scaffold. `Services` gains the `skills` and `files` slots (the
   `provide_slot` fallback of ADR 0053 #1 stays for older test beds).
2. **Held tools reach the owner.** New Inbox topic `catalog.hold` (core-written title, body
   = tool name, status, rule code; never upstream text). The catalog module sets
   `on_hold` to file one notice per held tool (dedupe per tool) and runs `rescan()` once
   at app start (not in the worker). The notice has a "Review the tool" button:
   `POST /panel/catalog/release` → the confirm page shows the reason, the held
   description and the one accepted before (boxed as untrusted) → `release_tool`. A
   `quarantined` tool needs a passkey (the store checks the token); a `changed` one the
   usual factor. Action `connector.update`, target `release_target(name, def_hash)`.
3. **Bulk effects review route mounted.** `POST /panel/inbox/effects/bulk` (ADR 0058 #3)
   is mounted with a `PgEffectsReview` built from the app's approvals, Inbox and catalog
   (Postgres only). The Inbox form that posts to it is not built yet (open).
4. **`catalog_annotate` is a builtin tool** in the default app (Postgres only; fakes mode has
   no annotation store).
5. **Panel catalog = shipped entries.** The Connect screen lists `catalog/connectors/*.yaml`
   by default and skips the `*.catalog.yaml` review records. The panel navigation gains
   "Notes" (`/notes/`).
6. **Image.** The app image installs `selfmcp-embedder` (wire schema only; the model runtime
   stays the optional `model` extra) and copies `catalog/` to `/app/catalog`. No release
   digests are written: `curated check --digests` refuses while locks are stubs and entries
   unreviewed (ADR 0058), so no entry gets `curated` trust in an image yet.
7. **No service names in core.** The scaffold's reserved names no longer list `mail` and
   `telegram`; first-party connector ids are read from the bundled `connectors/` folder
   (`SELFMCP_CONNECTORS_DIR` > `/app/connectors` > repo), as F6 / ADR 0020 #1 require.
   Installed and curated ids were already refused (ADR 0057 #8). The app image ships no
   `connectors/` folder, so there only the installed-id check applies.
8. **Test isolation.** The M1 front test now truncates `tool_call` too: pins are scored from
   call history, and the M4 suites leave calls behind (it failed once in the full run).

## Not done (open M4 items, recorded in PLAN Status)
- Catalog: periodic registry snapshot job in the worker (import is off by default); curated
  tags written on sync of a curated instance; `semantic.rerank` from search (flag off;
  embedder memory test B2); the bulk effects form in the Inbox; an embedder service in
  compose.
- Content: the gateway does not hand results > 200 KB or binary to the files store
  (ARCH §4.12); no profile editor and no "what the model sees" screen in the panel.
- Scaffold: panel screens for install reviews, Dockerfile builds and registry allow
  (CLI only); runner images must be rebuilt for the install `launcher`.
- Owner-blocked: the 10 real packages (#9, "catalog entries install and run read-only
  under 160 MB") need the download OK (`curated resolve` + `vendor_real.py fetch`);
  live Telegram/mail (B5); embedder measurement (B2); LLM tagging and eval runs (B3);
  CI (B1) and Windows (B7).

## Results (2026-12-04, dev Mac, Docker Desktop)

| Check | Result |
|---|---|
| `ruff check .`, `mypy packages` (345 files), licences, `tests/static` | ok |
| `selfmcp db upgrade` + `db check` (migrations 0007, 0008) | ok |
| unit native, `packages connectors` with Postgres required | 3069 passed, 5 skipped |
| unit in `python:3.12` Linux container | 3051 passed, 23 skipped |
| `make telegram-typecheck`, `telegram-test-own` | ok |
| `tests/integration -m "m1 or m2a or m2b or m3 or m4"` | 82 passed, 11 skipped, 3 failed, 19 errors |
| new: `tests/integration/test_m4_default_app.py`, `panel/test_catalog_hold.py` | pass |
| `make fakevps-e2e APP_IMAGE=selfmcp-app:m4int` | 15 errors |
| gitleaks v8.21.2 over history (35 commits, incl. efe5f78) | no leaks |

All 22 failing integration tests and all 15 fake VPS errors are one cause: the Docker
Desktop VM disk is full (`/` 100%, 0 bytes free; build cache 11.95 GB and 30 GB of unused
images reclaimable). Runner installs fail with `ENOSPC` at `/app/src` / `/app/pkg`, the
vaultd bed cannot write its key, the BuildKit build cannot start, and Postgres inside the
fake VPS cannot run `initdb`. Nothing was pruned: freeing that space deletes shared images
and caches and is the owner's decision. Until then, `make ci-local` is red on its
integration step and the fake VPS e2e has not run on this tree, so **no M4 item is marked
done**, and "no regression" is proven for the native and Linux unit suites only.

**Update (ADR 0060).** The owner freed the disk (~40 GB free). The rerun found two real
failures the ENOSPC errors had hidden: two integration tests still released a held tool
without an approval (the review fix below made it required). Both are fixed; the
integration suite, `make ci-local`, `make fakevps-e2e` and `make vault-stack-e2e` are
green, and #9 is met on the 10 real packages. Results and remaining gaps: ADR 0060.

## Review fixes (2026-12-04, M4 final review)

- **`catalog.hold` notices are closed and keyed per hold (major).** A release now calls
  the store's `on_release` callback, which marks the tool's pending `catalog.hold`
  notices `answered` (matched on the tool, so notices filed under the old key close too).
  The `dedupe_key` is `catalog.hold:<exposed_name>:<status>:<def_hash[:16]>`
  (`catalog.core.hold_notice_key`; `HeldTool` carries `def_hash`), so a later hold of the
  same tool, e.g. quarantined after a poisoning, files a fresh notice instead of reusing
  one that still says "definition changed".
- **`changed` holds need an approval at the store (minor).** `check_release` requires an
  `ApprovalToken` covering `connector.update` on `release_target(name, def_hash)` for
  every hold; `quarantined` still accepts a passkey only, `changed` any owner factor. The
  panel confirm flow already produced such a token, so it is unchanged.
- **`permission` RejectCode (`contracts/notes_git.py`)** is marked reserved: not emitted
  yet, kept so adding the check later is not a breaking contract change.

Tests: `panel/test_catalog_hold.py` (release closes the notice; a re-hold as
`quarantined` leaves exactly one pending notice with that status),
`catalog/test_m4_poisoning.py` (memory + Postgres: a `changed` release without, or with a
stale/foreign, token is refused; `on_release` gets exactly the released hold).
