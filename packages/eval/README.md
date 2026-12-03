# selfmcp-eval

Purpose: model-UX eval harness (WS8, ARCH §17.4, ADR 0009). Runs scenarios through real
clients (Claude Code `claude -p`, Codex `codex exec`; `claude-web` = claude.ai stub without a
browser driver, always skipped, B3) against the hub and a baseline arm
(same fixture tools, no hub), then scores them from `tool_call` rows, transcripts and the
fixture's call log.

Layout (`src/selfmcp_eval/`): `fixture/` catalog300 upstream (300 tools, traps, profile),
`scenarios.py` + `predicates.py` (YAML format), `runners/`, `tokens.py`, `groundtruth.py`,
`metrics.py`, `thresholds.py`, `report.py`, `harness.py`, `cli.py`.

Interface (`selfmcp-eval`):
- `fixture serve --port 8766 [--control-token T]` (token required off loopback);
  `fixture hub-commands [--declare-sends]` (send tools stay unclassified by default);
  `fixture install-profile --data-dir D`; `fixture effects`
- `scenarios` (validate/list `tests/eval/scenarios`)
- `run --suite m1 --client claude-code --runs 3 --server $SELFMCP_URL --fixture-url URL
  [--arm hub|baseline|both] [--db-url URL] [--mint-via cli|db|env] [--model M]
  [--fail-under tests/eval/thresholds.m1.yaml] [--claude-bare] [--allow-skip] [--dry-run]`
  → `eval-out/eval-report.md` + `.json`; exit 1 threshold fail, 2 bad config, 3 client skipped.

Hub arm needs: hub at `--server` (its public URL + `/mcp`), fixture registered via
`hub-commands`, fixture profile installed, and `selfmcp token create` on PATH (or `--db-url`
with `--mint-via db`). Tokens live run timeout + 10 min and are revoked after each case.
Codex auth: `CODEX_API_KEY`/`OPENAI_API_KEY`, else a copied `auth.json` written back if refreshed.

Test: `uv run pytest packages/eval -q` (DB tests skip without
`SELFMCP_TEST_DATABASE_URL`, see `deploy/compose.test.yaml`). No test calls a model: a fake
`claude` (`tests/fake_claude.py`) drives the real fixture and a fake hub.
