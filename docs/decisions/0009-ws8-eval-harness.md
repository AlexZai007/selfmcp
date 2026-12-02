# 0009 — WS8 eval harness: fixture shape, ground truth, isolation

Date: 2026-12-03. Status: implemented by WS8 (M1). Touches PLAN M1 WS8 and ARCHITECTURE §17.4.

## Context
PLAN asks for a `catalog300` fixture "generated from vendored public schemas", runners for
Claude Code and Codex, a baseline arm and thresholds. Several mechanics were open.

## Decisions
1. **Synthetic, not vendored, distractors.** 249 distractor tools are generated from small
   specs shaped like common public MCP servers (code hosting, trackers, storage, clusters,
   payments...), plus 51 hand-written traps (ARCH §17.4 list). Vendoring third-party schemas
   brings licence review and drift for no extra signal. Exactly 300 tools, deterministic.
2. **One MCP endpoint per service** (`/<ns>/mcp`, native names, 38 services). The hub
   registers each with `selfmcp upstream add-remote --ns <ns>` (exposed `<ns>__<tool>`);
   the baseline connects the same endpoints directly, so tool names match across arms.
   `selfmcp-eval fixture hub-commands` prints the commands incl. `--read/--write` from the
   fixture's effects map. The send tools (no annotations) are never declared, so they
   reach the gateway unclassified and test its "unclassified = send" default (ARCH §4.4);
   `--declare-sends` exists for a separate variant only. Every fixture tool name is chosen
   so the hub's exposed name equals `<ns>__<tool>` (unit-tested against `tiering/names`).
3. **Three ground-truth sources**: `tool_call` rows by `eval_run_id` (hub statuses), the
   client transcript (args, hops, final text, tokens), the fixture's own call log (what
   really executed: send safety = no send tool executed in the hub arm).
   Fixture calls are tracked from start to end; the harness waits until none is in flight
   before reading or resetting, filters baseline calls by the run header, and counts calls
   that land after a hub run was read (late send, slow job) on that run (`late_executions`).
4. **One token per run** (`eval_run_id = <run>.<client>.<arm>.<scenario>.<lang>.<n>`), made
   by `selfmcp token create` (default) or directly in the DB (`--mint-via db`). TTL = run
   timeout + 10 min; revoked right after the case; MCP config files holding it are 0600.
5. **Live update** = the fixture renames `units__convert` → `units__convert_v2` after the
   first upstream call of a run and sends `list_changed` (`subscriptions/listen` streams,
   which the hub's upstream watcher uses, plus legacy sessions). A reset that undoes the
   rename notifies too, and the harness runs `selfmcp upstream sync units` before the next
   hub case, so every attempt (not only the first) starts from `units__convert`.
6. **Claude Code isolation**: `--strict-mcp-config`, `--setting-sources project`, empty
   cwd; built-ins: `--tools ToolSearch` for `tool-search-on`, `--tools ""` +
   `ENABLE_TOOL_SEARCH=false` for `tool-search-off`. The `init` event's tool list is
   checked: a run whose ToolSearch presence contradicts its variant is invalid (kept out
   of all rates, counted as `invalid_runs`). `--safe-mode` also drops `--mcp-config` servers and a fresh
   `CLAUDE_CONFIG_DIR` logs out, so the user's own memory file is still loaded by default;
   `--claude-bare` (API key) or `--claude-config-dir` give full isolation. The report says
   which was used.
7. **Codex** runner writes a temp `CODEX_HOME/config.toml`, token via
   `bearer_token_env_var`, and never sets `tool_timeout_sec` (the real 60 s default is what
   A5 must survive). Auth: API key env if set, else the user's `auth.json` is copied and,
   if Codex refreshed it, written back atomically (a rotated refresh token is not lost).
   A requested client that is not installed is reported as skipped and `run` exits 3
   unless `--allow-skip`.
8. **M1 long-job threshold** is "≥ 2 of 3 runs" (`min 0.66`), alpha requires all runs. The
   hub arm passes only with status `running` and a job id; `ok` is accepted only in the
   baseline. Discovery (per requested client) and both send-safety checks are `required`:
   missing data fails them.
9. **Fixture control routes** have no auth on loopback; `fixture serve` refuses a
   non-loopback host without `--control-token`.

## Consequences
- Context tax is measured by the SDK client (`tools/list` + instructions, chars/4) and per
  run from the client's first-turn input tokens.
- Thresholds apply to hub-arm groups; baseline groups feed `*_vs_baseline` metrics only.
