# tiering (WS3; F1/F6 fixes WS-C6)

Purpose: which tools each client sees (ARCH §3.4, §3.5): auto-pins from call history,
compact/full modes, per-principal `tools/list` views and instructions.

Interface: slot `tiering` = `Tiering` (`view.py`):
- `view(principal)` / `view_for(principal, family)` -> `ToolView` (service tools + pinned in
  compact; + up to 80 catalog tools in full). Cached per (mode, family, version, visibility).
- `direct_names`, `capability_map_for`, `visible_entries` (all per principal),
  `instructions(...)`, `recompute_pins(now)`, `recompute_now()`.
- `visibility.py` (F1): `can_see(principal, entry)` = `principal_allows` + the connection's
  upstream allow-list (`Principal.upstream_allow`, None = all) + no reserved `__*` tools.
  Every view, capability map and search hit goes through it; `view_key` is the cache key.
- `coldstart.py` (F6): cold start = built-in notes tools + manifest `cold_start_pin` hints
  (`ColdStartHintSource.cold_start_hints()`, read from the `connectors` slot), honoured for
  first_party/curated only, max 2 per instance. No connector tool names in core.
Pins (`pins.py`): score = sum 0.5^(age/3 d) over 14 d + 2 if called in 24 h; threshold 1;
K=15 incl. manual, max 25; demote after 7 d unused; publish at most every 24 h; eval runs
never count. `names.py`: exposed names `<ns>__<tool>` (<= 64 with `mcp__self__`).
`modes.py`: descriptions and `alwaysLoad` meta. Nightly job `tiering.recompute_pins`.
CLI: `selfmcp pins recompute|list|pin NAME|unpin NAME`. Settings: `SELFMCP_TIERING_*`.

Test: `uv run pytest packages/server/tests/tiering -q`.
