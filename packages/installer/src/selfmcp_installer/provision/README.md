# selfmcp_installer.provision

Purpose: ARCH §13.4 provisioning (ADR 0064): fresh Ubuntu 24.04 over SSH -> hardened host
-> SelfMCP stack with vaultd behind Caddy, on a trusted hostname. Idempotent re-runs.

Interface:
- `phase_set.phases(ctx)` (the daemon's provider): `preflight` (this computer: OS, uv,
  disk, `~/.selfmcp`, TCP to SSH -> `NEEDS_USER` in a sandbox), `ssh` (host key shown
  before the password is sent, password once -> admin user + key, key login proven),
  `provision` (key only; sets `target.canonical_url`). Also the daemon's SSH
  `ServerStateStore` and owner setup token (cloud only). Settings beyond the state:
  `ctx.ssh_key_path`, `ctx.bundle_dir`, `ctx.app_image`, `ctx.extra["provision"]`.
- `ProvisionConfig` -> `await provision(cfg, server_copy=, resolve=, port_probe=)`.
  Steps: preflight, admin_user, wait_apt, base_packages, unattended_upgrades (security
  only, no auto reboot), docker (Engine >= 26), swapfile, ntp, reboot, sshd_hardening
  (live sshd offers publickey only, root locked), firewall, fail2ban, provider_probe
  (laptop reads a random banner; links per provider), deploy_files (vaultd on by
  default; `compose.ops.yaml`; `compose.updater.yaml` + token with an `updater` image,
  ADR 0082), images, validate, compose_up, healthz, hostname_tls, vault_db_role, stack,
  owner_bootstrap, backup_job (only with a `backup` image: overlay, host job, timers;
  ADR 0079), state (`install-state.json` = the installer's server copy).
- `tls`: chain own domain (A record checked) -> `<ip>.sslip.io` -> IP certificate
  (`shortlived`), each staging then production; rate limit / DNS refusal -> next;
  `hostname.json` on the server; a re-run keeps a working name unless `hostname_change`;
  `hostname_chain: false` = M1 fixed site.
- `env=fakevps` may skip only `FAKEVPS_SKIPS`; test-only knobs: `dns_overrides`,
  `probe_port_map`, `tls_verify_root`, `overlay`. Files reach the host with LF endings.

Test: `uv run pytest packages/installer/tests/provision -q` (any OS, no Docker);
`make e2e-install-provision` (fresh fake VPS, two pebbles); `make fakevps-e2e` (M1 bed).
