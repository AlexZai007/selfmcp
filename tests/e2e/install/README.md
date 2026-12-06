# tests/e2e/install/

Purpose: PLAN M5 install acceptance on real Docker (ADR 0064, ADR 0067). Skipped unless
the make target sets its switch, so `uv run pytest` stays Docker-free.

Interface:
- `compose.yaml` — own project `selfmcp-e2einstall`: the bed, production pebble
  (`pebble:14000`), staging pebble (`pebble:14001`), `pebble-challtestsrv` answering
  every name with the bed's IP.
- `harness_install.py` — `up` / `stop` (a second bed: `E2E_INSTALL_PROJECT`, `_NET`,
  `_*_PORT`); installer settings for env `fakevps`
  (`FlowContext.extra["provision"]`). Volumes are never removed: `up` recreates the bed
  container and empties its inner Docker folders in place.
- `test_install_provision.py` (`SELFMCP_E2E_INSTALL=1`) — phases 1/3/4 on a fresh fake
  VPS; the app connects as its own non-superuser role and only vaultd reads the vault
  tables (ADR 0070).
- `test_install_real_server.py` (`SELFMCP_E2E_INSTALL=1`) — the same fresh VPS, then
  phases 5-13 over HTTPS against its real `/setup/api` (setup token from
  `selfmcp admin setup-token`, TOTP sign-in, real MCP `status` calls) (ADR 0071).
- `test_install_release.py` (`SELFMCP_E2E_INSTALL_RELEASE=1`) — a fresh VPS installed
  from the signed release exactly as prod does (feed verified, images by digest from the
  registry, connectors, updater initialised at the release; re-run changes nothing). Own
  bed `selfmcp-e2erelease`; `make e2e-install-release`, removed by `-down`.
- `test_install_here.py` (`SELFMCP_E2E_INSTALL_HERE=1`) — the installer runs inside a
  fresh fake VPS (`start --here`, ADR 0107): the real CLI up to the local first login,
  then phases 1/3/4 from the signed release over 127.0.0.1 (`here_inside.py`); from
  outside password SSH is refused and the owner's key logs in. Own bed
  `selfmcp-e2ehere`; `make e2e-install-here`, removed by `-down`.
- `test_install_local.py` (`SELFMCP_E2E_LOCAL=1`) — `start --local` on this machine's
  Docker with vaultd (project `selfmcp-e2elocal-<run id>`), then phases 5-13 against that
  stack's real `/setup/api` (ADR 0073); containers and network removed, volumes kept.

How to test: `make e2e-install FIXTURE=macos|windows` (= `e2e-install-flow`, the whole
daemon flow on that home in a python:3.12 container, + `e2e-install-provision`);
`make e2e-install-local`; stop the provisioning bed with `make e2e-install-stop`.
