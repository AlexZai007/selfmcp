# selfmcp_installer.provision

Purpose: minimal M1 provisioner (ARCHITECTURE §13.4): fresh Ubuntu 24.04 over SSH ->
hardened host with Docker -> SelfMCP stack behind Caddy. Idempotent: a re-run reports no
changes. The full installer (wizard, scan, migration) is M5.

Interface:
- `ProvisionConfig` (validated before connecting; `load_config(yaml)` refuses passwords in
  files) -> `await provision(cfg) -> ProvisionReport` (steps with ok/changed/skipped/
  unavailable, `changed`, `skipped`, `to_json()`); `NeedsUser`, `ProvisionError`.
- Steps, in order: preflight, admin_user, wait_apt, base_packages, docker, swapfile, ntp,
  reboot, sshd_hardening (00-selfmcp.conf, `sshd -t`, 2-min auto-revert, fresh key login,
  timer disarm verified, `sshd -T`, live sshd offers publickey only, root locked),
  firewall (ufw for every `sshd -T` port + 80/443, key login re-proven, DOCKER-USER;
  `connectors: true` also installs `selfmcp-runner-fw` and the `connectors` profile),
  provider_probe,
  deploy_files, images, validate (`compose config`, `caddy validate`), compose_up, healthz,
  owner_bootstrap, state (`/opt/selfmcp/install-state.json`).
- `env=fakevps` may skip only `FAKEVPS_SKIPS` and only on a container (logged); its
  test-only `overlay` files land in `<deploy_dir>/overlay/` (+ `COMPOSE_FILE`).
- Files copied to the host always get LF line endings (`steps.unix_text`, ADR 0043), so a
  Windows checkout with CRLF deploys the same bytes as a Linux one.
- `write_local_env()` for Local mode. CLI: `python -m selfmcp_installer.provision
  run --config provision.yaml --password-stdin [--json]` or `local-env --state-dir ...`.

Test: `uv run pytest packages/installer/tests/provision -q` (scripted remote, no Docker);
`make fakevps-e2e` (real SSH, Docker, pebble).
