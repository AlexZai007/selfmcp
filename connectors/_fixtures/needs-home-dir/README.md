# needs-home-dir fixture

Purpose: many npm/PyPI servers write under `$HOME` at start; runners give
`HOME=/tmp/home` on the tmpfs (ADR 0020 #9, ARCH §4.7).

Interface: manifest `fx-home` (`run.tmpfs_mb: 64`). At start it writes
`$HOME/.cache/fx-home/blob` (`cache_mb` MB) and `$HOME/.config/fx-home/settings.json`,
and exits with code 3 if it cannot. Tool `home_status` reports what it wrote.

Test: `uv run pytest connectors/tests/test_fixtures.py -k home -q`.
