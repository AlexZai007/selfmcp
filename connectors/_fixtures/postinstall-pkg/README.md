# postinstall-pkg fixture

Purpose: an npm package with a `postinstall` script; install scripts must not run
unless the owner approved `source.install_scripts` (ARCH §4.4).

Interface: `package/` is published to the local npm registry (verdaccio, WS-C2) as
`@selfmcp-fixtures/postinstall-pkg@0.1.0`. No dependencies. `postinstall.js` only
writes `postinstall-ran.json` next to itself; tool `postinstall_status` reports whether
it exists. `mcp.js` is a dependency-free stdio MCP server (`initialize` handshake).

Test: `uv run pytest connectors/tests/test_fixtures.py -k postinstall -q` (needs Node).
