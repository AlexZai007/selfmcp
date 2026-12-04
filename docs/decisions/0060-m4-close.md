# 0060 — M4 close: real curated packages, lock constraints, release approval in tests

Date: 2026-12-04. Status: accepted (M4 done locally, with open items). Follows
[ADR 0059](0059-m4-integration.md) (integration, blocked on a full Docker disk) and closes
acceptance #9 of PLAN M4 (ADR 0020 #9, [ADR 0052](0052-ws-catalog-curated-registry-effects.md),
[ADR 0057](0057-ws-scaffold-build-sources.md)). Touches ARCH §4.4a (curated locks).

## Context
ADR 0059 left `tests/integration -m m4`, `make ci-local` integration and `make fakevps-e2e`
red on one cause (Docker VM disk 100%). The owner freed space (~40 GB free) and allowed the
public downloads for #9 (`curated resolve` + `vendor_real.py fetch`). Rerunning showed real
failures behind the disk error, and the real packages showed that the shipped catalog
records were written from upstream docs, not from the artifacts.

## Decisions
1. **Release approval in the integration tests.** Two Postgres tests still released a held
   tool without an approval (written before ADR 0059's review fix). They now assert the
   refusal and release with an `ApprovalToken` for `release_target(name, def_hash)`
   (`tests/integration/catalog/test_catalog_m4.py`, `gateway/test_gateway_m3.py`).
2. **PyPI locks resolve for the runner, not the host.** `curated resolve` runs
   `uv pip compile --python-version 3.12 --python-platform x86_64-manylinux_2_28`. On this
   tree the result equals the host resolution package-for-package; the flag keeps it so.
3. **Optional `constraints` in `selfmcp.lock/v1` (PyPI only).** A list of plain requirement
   ranges (`name<2`; no URLs, markers or options) appended to the resolver input and kept
   in the lock so a re-resolve gives the same tree. Needed because roots with open ranges
   (`mcp>=1.6`) resolve today to `mcp` 2.x, which renamed `McpError` and broke them.
4. **Curated pins moved to releases that run.** `time`, `fetch`, `git` 2026.11.27,
   `markitdown` 0.0.1a9, `calculator` 0.2.1 (the old pins fail to import against today's
   `mcp`/`pydantic`); `sqlite` (archived upstream) stays 2025.4.25 with `constraints:
   [mcp<2]`. npm entries keep their pins.
5. **Records follow the pinned artifacts.** Tools the artifacts list but the records lacked
   are added with effects: `time.get_time_ago` read, `filesystem.read_file` read
   (deprecated alias), `git.git_remote` read (redacted `git remote -v`), `git.git_merge`
   write, `everything.getResourceLinks`/`startElicitation`/`structuredContent` read. No
   entry has a `send` tool. `reviewed_at` stays empty: the owner still reviews effects and
   tags, so no release digests are written and no image grants `curated` yet.
6. **Licence gate of the vendor script** (`vendor_real.py`, test cache only): `CNRI-Python`,
   `MIT-CMU`, `HPND` count as permissive; exact free-text aliases (`3-Clause BSD License`,
   `BSD License`, ...) map to SPDX ids; `REVIEWED` names packages checked by hand:
   `mcp-server-sqlite` (no licence field; README says MIT), `pypdfium2` (free text;
   Apache-2.0 / BSD-3-Clause plus permissive build components).
7. **The real-package test speaks like the hub.** `tools/list` follows `initialize` +
   `notifications/initialized` (as `RunnerConnectors._initialize`); SDK stdio servers refuse
   earlier requests. `git` gets an empty `git init` in its volume first (`mcp-server-git`
   exits when `--repository` is not a repository). The test writes the listed tools and
   measured memory to `build/vendor-real/` (git-ignored) and puts the container log in the
   failure message.

## Results (2026-12-04, dev Mac, Docker Desktop, app image `selfmcp-app:m4close`)

| Check | Result |
|---|---|
| `curated resolve` (10 locks) + `vendor_real.py fetch` / `publish` | ok: 310 files vendored, licence gate passed |
| `tests/integration/scaffold/test_real_packages.py` | 11 passed (synthetic pipeline + 10 real packages) |
| `uv run pytest tests/integration -m m4 -q` | 59 passed, 0 skipped (first rerun: 1 failed, #1; 10 skipped until the locks were resolved) |
| `make ci-local` | all run steps passed: lint, mypy (345 files), licences, static, `db check`, unit native 3064 passed / 16 skipped, unit Linux 3057 / 23, integration `m1 or m2a or m2b or m3 or m4` 120 passed / 1 skipped, `tg-typecheck`, `tg-own`. Windows not run (B1/B7) |
| GreenMail mail tests (image pulled after the prune) | 12 passed (they were 11 of the native skips above) |
| `make fakevps-e2e APP_IMAGE=selfmcp-app:m4close` | 15 passed (no regression) |
| `make vault-stack-e2e APP_IMAGE=selfmcp-app:m4close` | 7 passed |
| gitleaks v8.30.1 (CI image) over history (37 commits) + staged change | no leaks |

Two earlier `ci-local` runs failed for reasons outside the code and passed on rerun: a
BuildKit frontend pull timed out (`selfmcp-vaultd:dev` had been pruned; rebuilt), and one
Linux unit test timed out connecting to the host test database.

Memory after `initialize` + `tools/list` (docker stats, limit 160 MiB, root filesystem
read-only, egress none): calculator 50.2, everything 29.1, fetch 68.9, filesystem 29.4,
git 60.5, markitdown 146.1, memory 18.7, sequential-thinking 19.3, sqlite 52.6,
time 58.6 MiB.

## Open (recorded in PLAN Status)
- **`markitdown` idles at 146 MiB of 160**: a real conversion will likely hit the limit.
  Raise its `memory_mb` (a budget decision, ARCH §1.2) or drop it from the curated set
  before release review.
- **No production path seeds a volume**: a fresh `git` instance exits until the owner puts
  a repository in `/data/repo`; it needs a setup step (clone/init) in the review screen.
- Owner review of the ten records (`reviewed_at`), then `curated check --digests` for the
  release; everything else listed in ADR 0059 "Not done" stays open.
