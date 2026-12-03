# 0034 — M2a close (done locally)

Date: 2026-12-03. Status: accepted. Closes M2a on the dev machine after ADR 0030
(integration), ADR 0031 (first review fixes), ADR 0032 (hub ↔ runner path, F7) and
ADR 0033 (independent review fixes).

## Context
ADR 0030 left M2a partial: the hub ↔ runner path, F7 and the WS-C5 front wiring were
open, and the fake-VPS connector scenarios had not run. ADR 0031–0033 closed those items
and the findings of two reviews. The integrator reran the whole PLAN M2a acceptance set
on the merged tree, with no test-only overrides, before committing.

## Decision
1. **M2a is done locally.** Every command in the PLAN M2a acceptance block passes on the
   dev machine. As with M1, "done in CI" waits for B1 (no GitHub CI run) and Windows unit
   runs wait for B1/B7. Elicitation in real clients (B2) was never part of M2a acceptance
   (ADR 0020 #37).
2. **ADR numbering stays as written.** 0031 (review fixes), 0032 (hub ↔ runner path) and
   0033 (independent review) did not collide, so nothing was renumbered.
3. **Two commits.** ADR 0031–0033 were built in the same tree at the same time and share
   many files (`policy.py`, `hub.py`, `compose.yaml`, ARCH, PLAN, the budget test), so
   they land as one commit that was tested as a whole; the close (this ADR + PLAN status)
   is the second. Splitting them by hunk would create commits that were never tested.

## Results (dev Mac, Docker Desktop, 2026-12-03)
| Command | Result |
|---|---|
| `make ci-local` | all run steps passed: lint, mypy (229 files), licences, static (F6 grep), stack-up (registries profile), `db upgrade` + `db check`, unit-native (`packages` + `connectors`, Postgres required) 1779 passed / 2 skipped, unit-linux (`python:3.12-bookworm`) 1765 passed / 16 skipped, integration `-m "m1 or m2a"` 29 passed / 1 skipped; "Windows: not run (B1/B7)" |
| `uv run pytest -q packages`, `uv run pytest -q connectors` | covered by unit-native and unit-linux above |
| `tests/integration -m "m1 or m2a"` with the registries profile | covered by ci-local integration above (the skip is the host DOCKER-USER check, which runs on the fake VPS) |
| `make fakevps-e2e` | 15 passed in 4m55s (M1 smoke + 7 connector scenarios: on-demand fixture, mail ×2 vs GreenMail, multi-step login, events → instance-bound rule, packet probes, bridge socket), with the real Argon2 default (no override in `harness.py`) |
| `make local-up && make local-smoke` | 6 passed |
| gitleaks 8.21 (docker) over every changed and new file | no leaks |
| personal-data grep over the same files (names, mail hosts, real domains, non-reserved IPs) | none: only `example.*` names, RFC 5737/documentation ranges, the `example.com` address in netdeny tests and Telegram's public ranges already in ARCH |

The fake VPS, pebble and the local stack were removed afterwards; only the test database
container is left running.

## Why
Marking M2a done only on a rerun of the full acceptance set, after the merges and with
the e2e running the shipped defaults, keeps PLAN honest: the earlier green fake-VPS run
had hidden an owner sign-in failure behind a test-only setting (ADR 0033).
