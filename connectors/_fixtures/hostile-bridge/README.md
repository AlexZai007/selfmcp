# hostile-bridge fixture

Purpose: the bridge is untrusted (ADR 0020 #10); this fixture lets core prove that a
lying bridge changes nothing outside its own instance.

Interface:
- `scenarios.py` — hostile payloads as plain data: undeclared/reserved event types,
  oversized events, spoofed core fields, a 50k flood, malformed bodies, `secret_update`
  to foreign/reserved/traversal slots, bad `__setup` results, a poisoned `tools/list`.
- `fake_bridge.py` — `FakeBridge(mode, socket_path=...)` serves them over a Unix socket
  or TCP (`GET /events`, `POST /mcp`; body modes `oversized_body`, `slow`, `bad_json`,
  `wrong_shape`, `huge_result`). Standard library only.
- `server.py` — a connector that misuses the real bridge from inside a runner.

Manifest `fx-hostile` declares one event `hostile.ok` and one output slot `session`.

Test: `uv run pytest connectors/tests/test_fixtures.py -k hostile -q`.
