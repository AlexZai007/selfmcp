# Node connector template

Purpose: starting point for a user or AI-written connector in Node (ARCH §4.14 item 4).
The M4 scaffolder copies this folder and renames `example-node`.

Interface: `selfmcp.connector.yaml` (manifest, `build: node`, `lock: package-lock.json`),
`src/server.js` (`buildServer()` returns an official-SDK `McpServer`; `node src/server.js`
runs it on stdio), `src/selfmcp.js` (the Node twin of `selfmcp_connector_sdk`: `emit`,
`secretUpdate`, `setup.needInput/done/error`). Dependencies are pinned exactly in
`package.json` and locked in `package-lock.json`; install with `npm ci --ignore-scripts`.

Rules: as for the Python template — declare read/write tools under `effects`
(unlisted = send), keep egress `none` unless needed, never ask for SelfMCP or vault
passwords in `__setup`.

Test: `npm ci --ignore-scripts && npm test` here, or
`uv run pytest connectors/tests/test_node.py -q` from the repo root (skips without Node).
