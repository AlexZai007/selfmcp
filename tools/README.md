# tools/

Repo maintenance scripts (not shipped).

| Script | Purpose | Run |
|---|---|---|
| `check_licenses.py` | Licence gate: fails on licences incompatible with AGPL-3.0-only (SSPL, BUSL, non-commercial, GPL-2.0-only, proprietary) | `make licenses` |
| `pack_connector.py` | Packs a connector + SDK + locked wheels as an offline `local` source tarball (ADR 0032); needs `selfmcp-runner-python:dev` and PyPI. Per connector, `[tool.selfmcp.pack]` in its `pyproject.toml`: `sdist` (source-only dependencies to build) and `precompile` (packages shipped as bytecode), ADR 0038 | `uv run python tools/pack_connector.py connectors/mail OUT_DIR` |
| `denylist_check.py` | Personal-term deny-list from a file kept outside the repo (`$SELFMCP_DENYLIST` or `~/.config/selfmcp/denylist.txt`); prints only entry numbers, never terms | pre-commit hook; `--all` for the whole tree |

Spikes from WS-V go to `tools/spikes/` (owned by WS-V).
