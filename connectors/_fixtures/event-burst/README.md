# event-burst fixture

Purpose: proves core event caps (ARCH §4.9, ADR 0020 #23: 20/s, 5,000 rows, 20 MB per
instance, then `degraded`). Service connector, test only.

Interface: manifest `fx-burst` (service, events `burst.tick` padded up to 16 KB and the
sensitive `burst.note`). Tool `burst(count, size, rate, kind)` emits through the bridge
and counts refusals instead of raising; `emitted` reports counters. Config
`autostart_count/size/rate` emits at start without any tool call.

Test: `uv run pytest connectors/tests/test_fixtures.py -k burst -q`.
