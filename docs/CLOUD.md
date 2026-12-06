# SelfMCP Cloud (beta) — operating the host

One server runs the owner's SelfMCP and a few invited testers' SelfMCPs, each a full,
separate stack. Design and threat notes: ADR 0104. Placeholders: `example.com` = your
domain, `203.0.113.10` = the server.

## Layout on the host

| Where | What |
|---|---|
| `/opt/selfmcp-cloud/compose.cloud.yaml` | front (Caddy, 80/443), web, provisioner, collector |
| `/opt/selfmcp-cloud/cloud.env`, `.env` | settings and secrets (0600, made once) |
| `/opt/selfmcp-cloud/release.env` | images every tenant runs |
| `/opt/selfmcp-cloud/tenants/<name>/` | one tester's stack (project `smt-<name>`) |
| `/opt/selfmcp` | the owner's stack, adopted as a tenant |
| `/opt/selfmcp-cloud/trash/` | deleted tenants (volume archives + stack folder) |

Names: `example.com`, `www.`, `cloud.` = landing; `admin.` = console; `<name>.` = tenant.
DNS: `A @` and `A *` to the server. Several domains may be listed (`CLOUD_DOMAINS`, first
that resolves wins); the owner's old URL stays as an alias.

## Install or update the host

```sh
make cloud-install CLOUD_HOST=203.0.113.10 CLOUD_SSH_KEY=~/.ssh/key \
  CLOUD_DOMAINS=example.com CLOUD_OWNER_TENANT=me [CLOUD_RELEASE=1]
```
Builds the images, uploads them, runs `deploy/cloud/host-install.sh` (idempotent). The
first run prints a one-time console setup link: password, then an authenticator code.

## Invites

Console → Invites: note, uses (1 = single person), days valid. The code is shown once;
send it with the landing URL. Revoke any time. From the host shell:
`docker compose -f compose.cloud.yaml exec web selfmcp-cloud invite --note x --uses 1`.

## What a tester does

Landing → **Join the beta** → code → name (`<name>.example.com`) → progress (2-4 min) →
**Set up your server** (password, recovery words, authenticator, statistics on/off) →
"Connect your AI" page with lines for Claude Code, claude.ai and Codex.

## Quotas and capacity

Defaults per tenant (`SELFMCP_CLOUD_TENANT_*`): app 400 MB, worker 256, orchestrator 192,
Postgres 192, vaultd 320, 1 CPU, 10 MCP servers, 2 GB disk (measured, flagged, not
enforced). Console → tenant → Limits changes them (restart of that stack). The host
refuses new sign-ups when free memory is below `SELFMCP_CLOUD_TENANT_RESERVE_MB` (900) or
disk below 3 GB, and the landing says so.

## Suspend, delete, purge

Suspend stops the stack (the front answers "paused"); Resume starts it. Delete asks for
the name, archives every volume to the trash (checked by reading it back), then removes
the stack. Purge in Trash is a second, explicit step. Restore = `docker volume create` +
untar each archive, put `stack/` back under `tenants/`, `adopt` or re-add the record.

## Updates

Put new image tags in `release.env` (or `make cloud-install CLOUD_RELEASE=1`), then
Console → Release → **Roll out**: testers one by one, the owner last; each is health
checked and put back on failure, and the rollout stops there. Versions per tenant show in
the table.

## Backups

Each tenant's own backup settings apply (ADR 0078); testers choose in setup. The host
copy: `/opt/selfmcp-cloud` + the `smt-*` volumes (stop a stack, tar its volumes).

## Scaling

Rough cost per tenant: 600-900 MB RAM when used, ~300 MB idle runners stopped. A 4 GB
server fits the owner + 2 testers; 8 GB about 6-7. Resize the VPS (same IP), nothing to
change; raise `SELFMCP_CLOUD_MAX_TENANTS` if needed.
