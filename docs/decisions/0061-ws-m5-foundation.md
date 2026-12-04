# 0061 — M5 foundation: installer contracts, path tables, synthetic homes, marker m5, dependency lock

Date: 2026-12-04. Status: accepted (done locally). Implements the "Interfaces" line of PLAN
M5. Touches ARCH §2, §13.2–13.9, §17.2. Reads ADR 0004, 0020 (#1, #13, #28, #30, #37),
0049, 0059, 0060.

## Context
M5 is built by parallel workstreams (Flow, Wizard, Provision, Scan, Filter, Migrate,
Trash, Fixtures; PLAN M5 "Boundaries"). Only this workstream edits the installer
contracts, `pyproject.toml`/`uv.lock` and the markers, so the seams, fakes, the synthetic
homes and the dependencies land first. Nothing here scans, filters, migrates or deletes.

## Decisions
1. **Contracts live in the installer** (`selfmcp_installer/contracts/`), not in core: no
   server code reads them. The server copy of the state is plain JSON
   (`InstallState.server_copy()`); the M1 `provision.steps.write_state` keeps its own small
   file until WS-Provision switches it to this model.
2. **`InstallState`** is one frozen pydantic model, `schema: selfmcp.install-state`,
   `version: 1`, 13 `PhaseRecord`s in ARCH §13.3 order, target (cloud/local), owner
   choices, scan/filter/upload summaries, per-client rewrite records, cleanup groups.
   `load_state` upgrades through `MIGRATIONS` and refuses a newer version with a plain
   reason (`StateTooNew`). The server copy drops local paths; `merge_server_copy` is the
   resume rule (server wins, local paths only when the install ids match, O14).
3. **The state never holds a secret.** A validator refuses any string, or any word of one,
   that `selfmcp_core.connectors.secretscan` marks (known prefix, bearer, URL credential,
   JWT, PEM). Entropy alone does not count (local paths would trip it; same rule as O20).
   Ordering rules are in the model: a client is `login_done` only after `self_added`,
   `verified` only after login, entries `removed` only after verification (§13.8);
   cleanup `trash` only when its gates hold (§13.7).
4. **Phase protocol**: `check(state) -> bool` (sync, "already holds"), `async run(state,
   ui) -> state`; `NeedsUser(msg)` and `PhaseFailed(msg)` are statuses, any other
   exception is a bug and propagates. `step`/`run_phases` are the one way phases run, so
   resume is uniform: finished phases are never repeated; a phase absent from the set
   records `FAILED` instead of reporting `DONE`; local mode skips `ssh`.
   `status_line` is exactly what `status --wait` prints: `DONE`,
   `NEEDS_USER: <instruction>`, `RUNNING: <phase> (<n>/13)`, `FAILED: <phase>: <reason>`.
5. **Wizard bridge**: `ask(Form) -> Answers`, `progress(line)`, `needs_user(msg)`. Forms
   are data (field kinds `text`, `secret`, `choice`, `multi_choice`, `confirm`,
   `retype_words`, `info`); `validate_answers` is the server-side check the real wizard
   must run (secrets only as `SecretStr`, disabled choices refused, one-line text).
6. **`Finding(kind, source_path, os, payload, sensitivity)`**: 16 kinds incl.
   `project_mcp_config` (read-only, O22), `excluded` (no content allowed),
   `permission_denied` (needs `fix`), `cloud_placeholder`. Payloads are hidden from
   `repr`; `public()` is what may be logged. `infer_entry` runs the shared
   `selfmcp_core.connectors.infer` on the **owner** channel with origin
   `config file <path>`.
7. **`Redaction(path, offset, original, vault_ref)`**: path relative POSIX on both OSes,
   offset in characters; placeholder `«vault:<ref>»`; `apply`/`restore` are exact
   inverses; `RedactionMap` is the `migration/redaction-map` vault item JSON.
   `Detection` is the pre-confirmation hit (entropy hits must be `report_only`).
   `precision_recall` is the shared gate formula.
8. **Path tables** (`paths/`): data + a resolver over an env map, so both OS tables run on
   any host. macOS bases `HOME`/`CODEX_HOME`; Windows `USERPROFILE`, `APPDATA`,
   `LOCALAPPDATA`, `CODEX_HOME`, `OneDrive`. Hard excludes: Claude transcripts
   (`projects/**/*.jsonl`), Codex `sessions/`, `archived_sessions/`, `history.jsonl`,
   `~/.selfmcp/**`; matching is case-insensitive. Sync roots (iCloud, OneDrive) for the
   Trash warning. ARCH *(verify)* paths carry `verify=True` (Windows iCloud, MSIX Desktop).
9. **Synthetic homes** (`tests/fixtures/home/{macos,windows}/` + `expected.yaml`):
   templates `{{home}}`, `{{onedrive}}`, `{{planted:<id>}}`, `{{bait:<id>}}`; values are
   generated at materialize time from a seeded RNG (stable per id; valid Luhn/IBAN/SNILS/
   INN checksums; fictional issuers), images are drawn by Pillow (SPECIMEN, ICAO code
   `UTO`). The tree holds no secret-shaped literal (gitleaks clean); a materialized copy
   is recognised by gitleaks (12 hits on macOS), so the values are realistic. Contents:
   25 planted values per OS (21 detect, 1 report-only, 3 in excluded files),
   6 bait values, 3 images, 2 vaults, 14 (macOS) / 15 (Windows) MCP rows with outcomes
   verified against today's `infer`, 8 drafts after de-duplication, Telegram offered for
   the same-account entry, device facts. Windows adds the OneDrive Known Folder Move
   vault, an OneDrive placeholder, both Claude Desktop config paths and a `cmd /c npx`
   entry: raw `infer` rejects it, the expected outcome is `draft memory` after
   WS-Migrate strips the wrapper.
10. **Markers** `m5` (all M5 tests) and `fixtures`; `tests/integration -m m5` is in
    `make ci-local` and CI (exit 5 tolerated until an M5 integration test exists).
11. **Dependencies, locked once for M5** (installer): `starlette`, `uvicorn`,
    `python-multipart` (wizard), `detect-secrets`, `pillow` (filter, images), `send2trash`
    (trash), `tomlkit`, `psutil` (clients), `fpdf2` (recovery kit, LGPL-3.0, compatible).
    Extra `ocr` = `rapidocr` + `onnxruntime`: locked, never installed by
    `uv sync --all-packages`, CI or the default install (fetched lazily, O8). `rapidocr`
    replaces the ARCH name `rapidocr-onnxruntime`, which has no Python 3.13 wheels.
    **Not added:** `pywin32` (ctypes reaches `SHQueryRecycleBinW`), a keyring, a QR library.

## What each workstream consumes
| Workstream | Uses |
|---|---|
| WS-Flow (`daemon.py`, `cli.py`) | `InstallState`, `dump_state`/`load_state`/`merge_server_copy`, `LOCAL_STATE_PATH`/`SERVER_STATE_PATH`, `run_phases`/`step`, `status_line`, `NeedsUser`/`PhaseFailed`, `FakeWizard`, `ScriptedPhase`, `new_state` |
| WS-Wizard (`wizard/**`) | `WizardBridge`, `Form`/`FormField`/`Choice`/`Answers`, `validate_answers`; deps `starlette`, `uvicorn`, `python-multipart`, `fpdf2` (recovery kit) |
| WS-Provision (`ssh/`, `provision/`) | `Phase` for phases 1, 3, 4; `Target`, `PhaseRecord.detail`; switch `write_state` to `server_copy()` |
| WS-Scan (`scan/`, `paths/`) | `Finding`/`FindingKind`/`Sensitivity`, `paths` tables + `resolve`/`excluded_by`/`sync_root_of`, `ScanSummary`, fixtures via `materialize(...).env` and `.is_placeholder` |
| WS-Filter (`filter/`, `redaction/`) | `Detection`, `Redaction`, `RedactionMap`, `apply`/`restore`, `precision_recall`, `SecretKind`, `HomeFixture.truth()`, `planted.SECRET_KIND`, images + `expected.yaml` `images`; deps `detect-secrets`, `pillow`, extra `ocr` |
| WS-Migrate (`migrate/`, `clients/`, `device/`) | `infer_entry`, `ClientRewrite` (order enforced), `UploadSummary`, `expected.yaml` `migration`/`drafts`/`offered`/`device_facts`, `safe_fact_value`; deps `tomlkit`, `psutil` |
| WS-Trash (`trash/`) | `CleanupGroup` (gates), `excluded_by`, `sync_root_of`; dep `send2trash` |
| WS-Fixtures (`tests/fixtures/home/**`) | the tree, `expected.yaml` schema `selfmcp.home-fixture/v1`, `planted.GENERATORS`/`BAIT`, `images.GENERATORS`, `tests/home/test_home_fixtures.py` |
| All | marker `m5`; `selfmcp_installer.testing`; only this workstream edits `contracts/`, `pyproject.toml`, `uv.lock` |

## Not done here
Every implementation: daemon and CLI commands, wizard server, phases, scanners, filter
detectors and the precision gate, migration, client rewrite, device registration and
helper, trash, recovery kit, `make e2e-install`. The trash lint (no `os.remove`/`unlink`/
`rmtree` in installer code) belongs to WS-Trash; it must allow-list
`ssh/keys.py::write_private`, which replaces the installer's own key file. Windows runs
nothing locally (B1/B7): the Windows table, Recycle Bin and ACL behaviour are unverified.

## Results (dev Mac, 2026-12-04)
See the table appended below after `make ci-local`.
