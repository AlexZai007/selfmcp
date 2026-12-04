# tests/e2e/install/

Purpose: PLAN M5 install acceptance on real Docker (ADR 0064, ADR 0067). Skipped unless
the make target sets its switch, so `uv run pytest` stays Docker-free.

Interface:
- `compose.yaml` — own project `selfmcp-e2einstall`: the bed, production pebble
  (`pebble:14000`), staging pebble (`pebble:14001`), `pebble-challtestsrv` answering
  every name with the bed's IP.
- `harness_install.py` — `up` / `stop`; installer settings for env `fakevps`
  (`FlowContext.extra["provision"]`). Volumes are never removed: `up` recreates the bed
  container and empties its inner Docker folders in place.
- `test_install_provision.py` (`SELFMCP_E2E_INSTALL=1`) — phases 1/3/4 on a fresh fake
  VPS; `test_vault_tables_readable_by_vaultd_only` is an expected failure until the app
  gets a non-superuser database role.
- `test_install_local.py` (`SELFMCP_E2E_LOCAL=1`) — `start --local` on this machine's
  Docker under project `selfmcp-e2elocal`, then phases 5-13 on the macOS synthetic home
  against the in-memory installer API; containers stopped at the end, volumes kept.

How to test: `make e2e-install FIXTURE=macos|windows` (= `e2e-install-flow`, the whole
daemon flow on that home in a python:3.12 container, + `e2e-install-provision`);
`make e2e-install-local`; stop the provisioning bed with `make e2e-install-stop`.
