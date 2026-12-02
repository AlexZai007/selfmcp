# tiering (WS3)

Purpose: which tools each client sees (ARCH §3.4, §3.5): auto-pins from call history,
compact/full modes, per-principal `tools/list` views and instructions.

Interface: slot `tiering` = `Tiering` (`view.py`):
- `view(principal)` / `view_for(principal, family)` -> `ToolView` (service tools + pinned in
  compact; + up to 80 catalog tools, pinned first, in full). Cached per (mode, family, version).
- `direct_names(principal)`, `instructions(...)`, `recompute_pins(now)`, `recompute_now()`.
Pins (`pins.py`): score = sum 0.5^(age/3 d) over 14 d + 2 if called in 24 h; threshold 1;
K=15 incl. manual, max 25; demote after 7 d unused; publish at most every 24 h; cold-start
set when there is no history; eval runs never count. `names.py`: exposed names
`<ns>__<tool>`, `mcp__self__` + name <= 64, abbreviation then hash. `modes.py`: descriptions
("SelfMCP (owner's hub): [ns]", tags in full mode, DRAFT for send) and `alwaysLoad` meta.
Nightly job `tiering.recompute_pins` (procrastinate, `0 4 * * *`), not under fakes/test.
CLI: `selfmcp pins recompute|list|pin NAME|unpin NAME`. Settings: `SELFMCP_TIERING_*`.

Test: `uv run pytest packages/server/tests/tiering -q`.
