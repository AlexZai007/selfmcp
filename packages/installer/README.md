# selfmcp-installer

Purpose: `selfmcp-install` — wizard, SSH provisioning, scanners, filter, upload and
migration, client rewrite, gated cleanup, recovery kit for macOS and Windows (ARCH §13).

State: all 13 phases are wired into the daemon (ADR 0067): each package contributes its
phases through `<pkg>.phase_set.phases(ctx)` (`daemon.PHASE_PROVIDERS`: provision, scan,
filter, upload, clients, trash) plus the wizard's own (wizard, owner, recovery kit) and
`localmode/` for `start --local`. Phases 8-12 talk to the server through
`upload.api.InstallerApi` + an owner session in `FlowContext`; **the server side of that
API does not exist yet** (WS-SetupAPI, PLAN M5), so a real run stops at phase 8 with a
plain message. Tests drive it with `testing.hub.FakeInstallerHub`.

Folders (PLAN M5 "Boundaries"): `daemon.py`/`cli.py`, `wizard/`, `ssh/` + `provision/`,
`scan/` + `paths/`, `filter/` + `redaction/`, `upload/` (phases 8, 9, 12; integration),
`migrate/` + `clients/` + `device/`, `trash/`, `localmode/`, `dryrun/` (`dry-run`, report
only, ADR 0094), `contracts/`, `testing/`.

Rule: installer code never deletes user data; local removal = `send2trash` only (a test
forbids `os.remove`/`unlink`/`rmtree`).

Interface: `selfmcp_installer.cli:main`.
Test: `uv run pytest packages/installer -q`; `make e2e-install FIXTURE=macos|windows`
(whole flow in a Linux container + provisioning on a fresh fake VPS);
`make e2e-install-local` (Local mode on this machine's Docker).
