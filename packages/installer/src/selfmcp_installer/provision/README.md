# selfmcp_installer.provision

Purpose: ARCH §13.4 provisioning (ADR 0064): fresh Ubuntu 24.04 / 26.04 over SSH -> hardened
host -> SelfMCP stack with vaultd behind Caddy, on a trusted hostname. Idempotent re-runs.

Interface:
- `phase_set.phases(ctx)` (the daemon's provider): `preflight` (this computer: OS, uv,
  disk, `~/.selfmcp`, TCP to SSH -> `NEEDS_USER` in a sandbox), `ssh` (host key shown
  before the password is sent, password - or `--ssh-key` on key-only providers, ADR 0086 -
  once -> admin user + key, key login proven),
  `provision` (key only; sets `target.canonical_url`). Also the daemon's SSH
  `ServerStateStore` and owner setup token (cloud only). Settings beyond the state:
  `ctx.ssh_key_path`, `ctx.bundle_dir`, `ctx.app_image`, `ctx.extra["provision"]` (from a
  checkout: `archives.write_settings`, `make vps-install`, ADR 0103). Prod with no images:
  `release` reads and verifies the signed feed (`release_feed`, `release_channel`).
- `ProvisionConfig` -> `await provision(cfg, server_copy=, resolve=, port_probe=)`.
  Steps: preflight, admin_user, wait_apt, base_packages, unattended_upgrades (security
  only, no auto reboot), docker (Engine >= 26), swapfile, ntp, reboot, sshd_hardening
  (live sshd offers publickey only, root locked), firewall, fail2ban, provider_probe
  (laptop reads a random banner; links per provider), deploy_files (vaultd on by
  default; `compose.ops.yaml`; `compose.updater.yaml` + token with an `updater` image,
  ADR 0082), images, validate, compose_up, healthz, hostname_tls, vault_db_role, stack,
  updater_init (release only), owner_bootstrap, backup_job (only with a `backup` image: overlay, host job, timers;
  ADR 0079), state (`install-state.json` = the installer's server copy).
- `tls`: own domain -> `<ip>.sslip.io` -> IP cert, staging then production each.
- `env=fakevps` may skip only `FAKEVPS_SKIPS`; test knobs: `dns_overrides`,
  `probe_port_map`, `tls_verify_root`, `overlay`. Files reach the host with LF.

Test: `uv run pytest packages/installer/tests/provision -q`; `make e2e-install-provision`
/ `make e2e-install-release` (fake VPS); `make fakevps-e2e`; `make realvps-e2e`.
