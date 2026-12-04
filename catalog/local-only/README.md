# Local-only catalog (`catalog/local-only`)

Purpose: data that decides where an MCP found in a client config runs by default: on the
owner's computer (kept in the client next to `self`) or on the server (ADR 0083, 0085).

Files:
- `signals.yaml` — `selfmcp.placement-signals/v1`: package name parts, options, description
  words and their weights; the threshold for "keep on this computer"; `headless_parts`
  (names for which `--headless` counts). `description_cap` stays below `threshold`.
- `<id>.yaml` — known local-only packages: plain connector manifests with
  `placement: device` (no lock, no review record; they never run on the server).

Read by `selfmcp_core.connectors.placement.load_local_only(dir)`; the installer ships this
folder in its wheel (`_catalog/local_only`), the server image under `/app/catalog`.
No code names these packages (`tests/static/test_no_local_only_names.py`); add a word or
a manifest here.

Test: `uv run pytest packages/core/tests/connectors/test_placement.py -q`.
