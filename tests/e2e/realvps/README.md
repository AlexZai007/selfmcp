# tests/e2e/realvps/

Purpose: the real installer against a real, disposable VPS (ADR 0086, PLAN B2): Docker,
stack, vaultd, real Let's Encrypt via `<ip-dashed>.sslip.io` (staging, then production),
hardening, owner with password + TOTP, MCP over HTTPS with a static token and OAuth.

Interface:
- `harness_realvps.py install|owner|token|smoke|oauth|facts` — the server comes only from
  `SELFMCP_REAL_VPS_HOST` and `SELFMCP_REAL_VPS_KEY` (the key the provider put on root;
  it becomes the installer key). Never write an address or key path into the repo.
- `test_realvps.py` (`SELFMCP_REAL_VPS=1`) — public trust of the certificate, MCP smoke,
  DCR + PKCE + refresh rotation, password SSH refused, ufw/fail2ban, owner key for root
  and the admin user.

State: `build/realvps/` (git-ignored): installer home, image archives, `results/*.json`,
`owner.txt` and `token.txt` (0600; the test owner's password, TOTP secret, recovery
phrase and the static token).

How to test: `make realvps-e2e` (builds `linux/amd64` images; `REALVPS_PLATFORM` for arm
servers). `REALVPS_CONNECTORS=1` adds the full profile (ADR 0095): runner and egress
images, orchestrator, runner firewall, bigger-host memory limits (`FULL_MEM_LIMITS`). Re-runs are idempotent and do not issue new certificates (`hostname.json`).
Without the env vars everything here is skipped.
