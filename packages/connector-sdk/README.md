# selfmcp-connector-sdk

Purpose: the only SelfMCP package a connector may import (ARCH §4.15), besides the public
`mcp` SDK. Standard library only; never imports `selfmcp_core` or `selfmcp_server`.

Interface (`import selfmcp_connector_sdk as sdk`):
- `sdk.setup` — `__setup` result builders: `need_input(...)`, `done(...)`, `error(...)`,
  field helpers `text_field`, `password_field`, `choice_field`; `parse_request(arguments)`.
- `sdk.bridge` — `emit(type, data)` / `aemit(...)` and `secret_update(slot, value)` to the
  bridge on loopback (`SELFMCP_BRIDGE_URL`, default `http://127.0.0.1:8081`). Events over
  16 KB are refused locally; the app re-validates everything anyway (the bridge is untrusted).
- `sdk.log` — `get_logger(name)` with a filter that redacts values passed to
  `register_secret(value)` (setup answers, secret outputs).
- `sdk.RESERVED_TOOLS` — `__setup`, `__health`, `__notify`; the `__` prefix is reserved.

Status: M2a skeleton (WS-C0). Fixture and mail connectors (WS-C4) build on it.

Test: `uv run pytest packages/connector-sdk -q`.
