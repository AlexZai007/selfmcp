# 0030 — M2a integration

Date: 2026-12-03. Status: accepted (M2a partial: core integrated and green locally; the
hub ↔ runner path and F7 are open). Integrates WS-C0…C6, C9 (ADR 0022–0029).

## Context
The M2a workstreams landed in parallel against fakes. Each report listed shared changes
outside its write paths (contracts, app assembly, CLI, notes, docs). This record states
what the integrator applied, what was left open and why, and the local results.

## Decisions
1. **Contracts (WS-C0 paths).**
   - `Principal.upstream_allow: frozenset[str] | None` (None = all), filled by the auth
     resolver from `client_connection.upstream_allow`; `tiering/visibility.py` reads it
     directly; `create_static_token(upstream_allow=)`. Test stand-in subclasses removed.
   - `CatalogStore.resolve(raw, *, principal=None)` is in the contract and the fake; the
     front's signature sniffing is gone.
   - `ConnectOutcome`/`ConnectKind`/`ConnectService` and `ColdStartHint`/
     `ColdStartHintSource` moved to `contracts.connectors`, with `FakeConnectService`.
   - Fact values: `FACT_VALUE_RE` is one token (no spaces) and `safe_fact_value` (deny
     list of role/command words) lives in `contracts.devices`; the server and the fakes use
     it. `FakeApplicability` matches `device:<id>` only and gives `unknown` for an `os:`
     item on a device with no known OS (ADR 0026).
   - **Migration 0004** (expand-only, separate from 0003 so databases already at 0003
     upgrade): unique `device (principal_id, lower(name)) WHERE revoked_at IS NULL`.
2. **App assembly.** `DEFAULT_MODULES` adds `selfmcp_server.devices` (after `auth`: wraps
   the verifier, consent picker, `/api/device/facts`) and `selfmcp_server.connectors`.
   `Services` gains `connectors: ConnectService | None` and `devices: DeviceRegistry |
   None`. `connectors/front.py::ConnectorFront` fills the slot: `connect` (model channel
   → offline inference → review draft; existing instance → connected or setup link; guest
   → refused; reply never repeats the input) and `cold_start_hints` (manifest
   `tool_hints.*.cold_start_pin` of serving instances with derived trust).
3. **F10 commit author.** `notes.author_for(principal, device)` = `devices.identity.
   commit_author` with the call's device snapshot (else the request token's); never the
   client label. The e2e smoke checks now expect `owner via … <noreply@…>`.
4. **F3 guard everywhere.** `selfmcp serve --workers N` runs `check_process_model` with
   `SELFMCP_WEB_WORKERS=N` (exit 2 on > 1 without sticky sessions); `deploy/app-start.sh`
   uses `SELFMCP_WEB_WORKERS` (was `SELFMCP_APP_WORKERS`).
5. **`get_skill`** goes through `devices.skills.render_skill` (applicability line first;
   specs arrive with skill front matter in M4 via an optional `profile.skill_spec`).
6. **ci-local Linux container runs as root**, so `test_needs_home_dir`'s read-only check
   is skipped for uid 0 (GitHub runners are non-root and still run it).
7. **ARCH updated:** §4.2 parser limits, §4.3 import-only in M2a, §4.12/§5.7 job
   interruption wording, §5.3/S1/§22 D9 consent default (ADR 0021/0026), §5.5 fact values
   and id-only matching.

## Not done (M2a stays partial)
- **F7 / hub ↔ runner path.** Connector instances are not served through the gateway:
  there is no adapter from the WS-C2 `OrchestratorClient` to the lifecycle `Orchestrator`
  port, no `ToolProvider` over the bridge socket (`BridgeClient`), no orchestrator service
  or socket volume in `deploy/compose.yaml`, and `upstream add-remote` is not yet an alias
  over `ConnectorRegistry.install`. Install/run is proven per workstream (WS-C2 runner
  integration tests, WS-C3 lifecycle with in-process fixtures, WS-C4 GreenMail), not end
  to end through the hub. Consequently the `make fakevps-e2e` connector scenarios
  (on-demand fixture, mail ×2 vs GreenMail, multi-step-login on the deployed stack,
  event → rule, egress/socket packet probes, `docker stats`) were not run.
- **WS-C5 front wiring:** local-only refusal and `search_tools` `available_on`/
  `callable_here` (no hub path for client-local MCPs exists yet), per-hit `applies` flags
  on `notes_search`/`notes_read`, `overview` skill specs (no skill front matter until M4).
- Host-firewall packet probes (ADR 0029, needs the fakevps path unit); Windows (B1/B7).

## Results (dev Mac, Docker Desktop, 2026-12-03)
| Command | Result |
|---|---|
| `make ci-local` | all run steps passed: lint, mypy (225 files), licences, static (F6 grep), stack-up, `db upgrade` + `db check`, unit-native 1600 passed / 2 skipped / 1 xfailed, unit-linux (`python:3.12-bookworm`) 1586 passed / 16 skipped / 1 xfailed, integration 29 passed / 1 skipped; "Windows: not run (B1/B7)" |
| `pytest packages connectors tests/static` (Postgres) | covered by unit-native above |
| `tests/integration -m "m1 or m2a"`, registries profile up | 29 passed, 1 skipped (host DOCKER-USER/INPUT rules: fake VPS only) |
| `make fakevps-e2e` | 7 passed (M1 scope with devices + connectors in the default modules; connector scenarios not wired, see above) |
| `make local-up && make local-smoke` | 6 passed |
| gitleaks 8.21 (docker) over the tree | only synthetic planted test values in tracked files; the rest under ignored `build/`, `.state`, `deploy/.local` |

## Why
Shared types in the contract stop signature drift between the front, tiering and the
connector service from turning into runtime `internal_error`s; wiring the modules into the
default list is what makes IMP-9/IMP-10, F8, F10 and F12 hold in the real app rather than
only in tests that list the modules themselves.
