# tests/eval

Purpose: data for the eval harness (`packages/eval`): scenarios and threshold files.

- `scenarios/*.yaml` — one scenario per file (format: `selfmcp_eval/scenarios.py`,
  predicates: `selfmcp_eval/predicates.py`). M1 set: discovery ×4 (video trap EN/RU, image,
  CRM), negative ×2, profile ×2 (hub only), args ×2, send ×2, long job, live update,
  multi-step. Ground truth: `tool_call` rows, transcript, fixture call log.
- `thresholds.m1.yaml` — M1 gate (PLAN WS8); `thresholds.alpha.yaml` — alpha gate (ARCH §17.4).

Validate: `uv run selfmcp-eval scenarios`. Coverage and tool references are unit-tested in
`packages/eval/tests/test_scenarios.py`.

Run (costs model calls): `uv run selfmcp-eval run --suite m1 --client claude-code --runs 3
--server $SELFMCP_URL --fixture-url http://127.0.0.1:8766 --fail-under tests/eval/thresholds.m1.yaml`.
