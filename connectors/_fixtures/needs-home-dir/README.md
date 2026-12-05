# needs-home-dir fixture

Purpose: many npm/PyPI servers write under `$HOME` at start; runners give
a writable `HOME`: the MCP's data folder `/data/mcp` (ADR 0020 #9, ADR 0100, ARCH §4.7).

Interface: manifest `fx-home` (`run.tmpfs_mb: 64`). At start it writes
`$HOME/.cache/fx-home/blob` (`cache_mb` MB) and `$HOME/.config/fx-home/settings.json`,
and exits with code 3 if it cannot. Tool `home_status` reports what it wrote.

Test: `uv run pytest connectors/tests/test_fixtures.py -k home -q`.
