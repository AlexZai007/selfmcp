# bridge

Purpose: runs inside every connector container as its parent process: stdio MCP <->
HTTP on a Unix socket for the app, plus a loopback endpoint for connector events and secret
updates (ARCH §4.8, §4.9). Untrusted by design: the app re-validates everything (ADR 0020 #10).

Interface (`selfmcp-bridge -- <connector command>`, env from the orchestrator):
- App side, `/run/bridge/bridge.sock`, bearer `SELFMCP_BRIDGE_APP_TOKEN` (never passed to
  the child): `POST /mcp`, `GET /mcp` (SSE), `GET /events?after=&wait=`,
  `GET /secret_updates`, `GET /healthz` (child state, own RSS, rejection counters).
- `GET /mcp` has one reader at a time (a new one ends the older). The child's requests
  that got no answer yet are sent again to a new reader; each message carries the ids of
  the app's requests pending when the child sent it (SSE field `pending:`, ADR 0044).
- Connector side, `SELFMCP_BRIDGE_URL` (127.0.0.1:8081), bearer `SELFMCP_BRIDGE_TOKEN`:
  `POST /emit` (declared types, <= 16 KB, 20/s burst 100), `POST /secret_update` (declared
  output slots only). Queues are bounded (10k events, oldest dropped).
- Starts as root only to write the config files (`SELFMCP_BRIDGE_FILE_<n>` -> `/config`,
  0440, never passed on; ADR 0100), spawn the connector as uid 10001, then drop to 10002.
- `install.py`: the install step (npm `--ignore-scripts`, pip `--only-binary :all:` unless
  install scripts are approved; git by commit SHA; local by tarball sha256).
- `volume_tools.py`: volume helper (prep, put, usage, copy-verify).
- Standard library only, threads not asyncio: ~11 MB RSS idle, 12 MB after 400 events
  (budget 15 MB, ADR 0029).

How to test: `uv run pytest packages/bridge` (real child process and sockets);
container behaviour in `tests/integration/runners`.
