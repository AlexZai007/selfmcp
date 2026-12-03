# echo-service fixture

Purpose: the simplest on-demand connector for core tests (install, call, idle stop,
volume survives restart/update, secret slot injection). Test only, never shipped.

Interface: manifest `fx-echo` (`instances: multiple`, egress `none`, volume `state`).
Tools: `echo`, `add`, `slow` (long running), `greet` (shows `{config.greeting}`),
`token_fingerprint` (proves `FX_ECHO_TOKEN` was injected without revealing it),
`counter_get` / `counter_increment` (state in the volume), `note_send` (unlisted in
`effects`, so `send`), `__health`.

Test: `uv run pytest connectors/tests/test_fixtures.py -k echo -q`.
