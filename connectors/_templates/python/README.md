# Python connector template

Purpose: starting point for a user or AI-written connector in Python (ARCH §4.14 item 4).
The M4 scaffolder copies this folder and renames `example` / `example_connector`.

Interface: `selfmcp.connector.yaml` (manifest), `src/example_connector/server.py`
(`build_server()` returns an `mcp` `MCPServer`; `python -m example_connector` runs it on
stdio). Imports allowed: `selfmcp_connector_sdk`, `mcp`, the standard library and the
dependencies declared in `pyproject.toml` (pinned by `uv.lock`).

Rules: declare read/write tools under `effects` (unlisted = send); keep egress `none`
unless the connector needs the network; never ask for SelfMCP or vault passwords in
`__setup`; register secrets with `selfmcp_connector_sdk.log.register_secret`.

Test: `uv run pytest connectors/_templates/python -q` (from the repo root), or
`uv run pytest` inside a scaffolded copy.
