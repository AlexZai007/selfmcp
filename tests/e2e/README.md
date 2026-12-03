# tests/e2e/

Purpose: end-to-end checks against real containers (marker `e2e`). Skipped unless the
make target sets its switch, so `uv run pytest` stays Docker-free.

| Test | Started by | Proves |
|---|---|---|
| `test_fakevps.py` | `make fakevps-e2e` | provisioning from scratch (no `unavailable` steps, owner bootstrap token 0600); live sshd offers publickey only; HTTPS `/healthz` with a pebble certificate; `/mcp` 401 + `resource_metadata`; static token: `server/discover`, `tools/list` (modern + legacy), `notes_write` with the commit in git, fixture `echo` via `search_tools` + `call_tool`; access and error logs without query strings; second run changes nothing, < 2 min |
| `test_fakevps_connectors.py` | `make fakevps-e2e` | orchestrator service + host firewall chains; on-demand fixture via MCP; event-burst x2 -> only the bound rule notifies; mail x2 vs GreenMail through the egress proxy + `mail.received` rule; multi-step login on the setup page (owner password + TOTP, answers not logged); packet probes from a runner network; bridge socket subpath + token; `docker stats` (ADR 0032) |
| `test_local_smoke.py` | `make local-smoke` | Local mode: `/healthz`, `/readyz` (real Postgres), `/mcp` 401, loopback-only bind, no Caddy; bootstrap token: discover, tools/list (both eras), `notes_write` commit |

`probe.py` runs inside the app image on the fake VPS network (real DNS name, port 443,
pebble's live root). It prints JSON and never prints the token. `PROBE_STEPS` runs
`search_tools`/`call_tool` steps; `PROBE_SETUP` drives a connector setup page.

Test: `make fakevps-e2e`; `make local-up && make local-smoke`.
