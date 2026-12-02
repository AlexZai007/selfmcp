# 0015 — WS7: review fixes (live sshd check, firewall ports, test overlay, log filters)

Date: 2026-12-03. Status: implemented by WS7 (M1). Follows ADR 0011. Touches
ARCHITECTURE §4.3, §12.1, §13.3, §13.4, §17.1.

## Context
An independent review of WS7 found that the fake VPS e2e could not reach the WS4 remote
fixture, that several e2e checks were optional, and that some host-hardening checks could
pass while the server was still open. These decisions change how WS7 behaves.

## Decisions
1. **"Password login refused" means the running sshd does not offer it.** The check sends
   no credential. It asks the live daemon which auth methods it offers
   (`asyncssh.get_server_auth_methods`) to the admin user and to a random non-existent
   user, and fails if `password` or `keyboard-interactive` is offered. Root is not a valid
   probe, because `PermitRootLogin prohibit-password` refuses root passwords anyway.
   `sshd -T` stays as a check of the config files only.
2. **Re-runs repair a half-finished hardening.** If the drop-in is in place but the
   auto-revert timer is still armed, or the running ssh service started before the
   drop-in's mtime, the restart, key login and disarm sequence runs again. A
   socket-activated sshd that is not running counts as current.
3. **The auto-revert timer is disarmed with `check=True`, then verified.** After the stop,
   `systemctl is-active` must not report it as active. Otherwise the step fails rather
   than letting password login come back two minutes later.
4. **ufw allows every port from `sshd -T`, never an assumed 22.** If this run enabled ufw,
   a fresh key login must work. If it does not, ufw is disabled again and the step fails.
5. **Test-only `overlay` config (env=fakevps only).** The listed files are copied to
   `<deploy_dir>/overlay/`. An `overlay/compose.yaml` is added through `COMPOSE_FILE` in
   the compose `.env`, so later `compose up --remove-orphans` runs keep the extra service
   and stay idempotent. The fake VPS uses it to run the WS4 remote fixture as service
   `remote-fixture`. The app registers it from `SELFMCP_GATEWAY_REMOTES` (namespace
   `fixture`; `echo` and `add` declared read). `upstream add-remote` from a CLI process is
   not used for this, because the running app loads upstreams only at start. The e2e
   takes the exposed tool name from `search_tools`; it is not hard-coded.
6. **The e2e has no optional checks.** It requires a token, a 401 with
   `resource_metadata`, a successful `server/discover`, `tools/list` in both eras, and
   `notes_write` with its commit and author in `/data/notes`. It requires the fixture's
   `echo` to work, no `unavailable` steps, and the owner bootstrap token at mode 0600.
   Local smoke has the same checks, except for the fixture.
7. **Caddy's default logger is filtered too** (query string, Authorization, Cookie,
   Mcp-Session-Id). This covers `http.log.error` lines written while the app is down.
   The access log also drops `Mcp-Session-Id`.
8. **IPv6 runner rules.** `selfmcp-docker-user.sh` adds the same chain to `ip6tables`
   (drop to `fe80::/10`, `fc00::/7` and optionally `SELFMCP_HOST_IP6`) from the runner
   pool `SELFMCP_RUNNER_POOL6` (default `fd5e:1f00:213::/48`). It does this when Docker
   has an IPv6 `DOCKER-USER` chain. Requirement for M3: the orchestrator gives runner
   networks IPv6 only from that pool, and only when the IPv6 chain exists.
9. **Local secrets are written 0600 before any content** (`write_private`: `O_EXCL` 0600
   on POSIX, `icacls` on the empty file on Windows): the installer key, `local.env` and
   the fake VPS root password. `local.env` points to `app.env` by absolute path.
10. **TOFU is visible.** The CLI summary prints `host key: SHA256:... (first seen,
    recorded | matches the record)`.
11. **Caddyfile values are token-safe.** `acme_ca` and `acme_email` reject
    `{ } # " ' \` and backticks.

## Consequences
- The WS4 fixture's `main()` keeps the SDK's loopback-only Host allow-list. The fake VPS
  works around this with `tests/fake_vps/overlay/fixture_launch.py`. WS4 should make
  `--host` set `streamable_http_app(host=...)` or an allowed host.
- ARCHITECTURE §13.4 (O10 wording, ufw ports), §4.3 (IPv6 pool) and §12.1 (error log)
  should state the above.
