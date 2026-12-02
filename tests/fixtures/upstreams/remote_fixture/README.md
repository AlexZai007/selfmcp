# remote_fixture

Purpose: a minimal remote MCP upstream (Streamable HTTP, dual era) for gateway tests and
the fake-VPS e2e. No network access, no secrets; binds 127.0.0.1 by default.

Tools: `echo(text)`, `add(a, b)`, `slow(seconds)`, `send_message(to, text)` (no annotations,
so the gateway treats it as send), `fail(message)`, `big_result(kb)`, `whoami(value)` (echoes
the Authorization header), `toggle_extra()` (adds/removes `extra`, sends list_changed).
Route `/broken` fails every request with an error that echoes the Authorization header.
`legacy_only=True` / `--legacy-only`: a pre-2026 server (no `server/discover`, `initialize`
only; `list_changed` sent on every legacy session). `SENT` lists executed `send_message` calls (tests prove drafts were not executed).

Run: `uv run python tests/fixtures/upstreams/remote_fixture/server.py --port 9100`
(endpoint `/mcp`). In tests: `serve_in_thread()` -> `(url, stop, server)`.
Typical connect: `selfmcp upstream add-remote --ns fx --url http://127.0.0.1:9100/mcp
--read echo --read add --read slow --read fail --read big_result --read whoami`.
