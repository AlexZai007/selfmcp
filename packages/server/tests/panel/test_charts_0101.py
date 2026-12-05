"""ADR 0101: chart geometry (axes from zero, round maximum, ticks that do not collide,
hover points, ranked bars, a split bar)."""

from __future__ import annotations

import itertools
from datetime import date, timedelta

import pytest

from selfmcp_server.panel import charts

pytestmark = [pytest.mark.panel]


def test_nice_max_and_compact_numbers() -> None:
    assert charts.nice_max(0) == (4.0, 1.0)
    assert charts.nice_max(3) == (3.0, 1.0)
    top, step = charts.nice_max(37)
    assert top >= 37 and top / step <= 4
    assert charts.nice_max(1234)[0] in (1250.0, 1500.0, 2000.0)
    assert charts.compact(1234) == "1.2k" and charts.compact(2_500_000) == "2.5M"
    assert charts.compact(12.0) == "12" and charts.compact(0.5) == "0.5"


def test_time_chart_shapes() -> None:
    days = [date(2026, 12, 1) + timedelta(days=i) for i in range(30)]
    calls = [i % 7 for i in range(30)]
    errs = [1 if i % 10 == 0 else 0 for i in range(30)]
    c = charts.time_chart(days, [charts.Series("calls", "Calls", calls),
                                 charts.Series("errors", "Errors", errs, "err")])
    assert c["grid"][0]["label"] == "0" and c["grid"][0]["y"] == c["base"]
    assert c["series"][0]["area"].endswith("Z") and not c["series"][1]["area"]
    assert len(c["points"]) == 30 and c["points"][0]["v"] == ["0", "1"]
    xs = [t["x"] for t in c["xticks"]]
    assert xs == sorted(xs) and len(xs) <= 8 and c["xticks"][-1]["label"] == "Dec 30"
    assert all(b - a >= 40 for a, b in itertools.pairwise(xs))
    assert not c["empty"]
    empty = charts.time_chart(days[:7], [charts.Series("calls", "Calls", [0] * 7)])
    assert empty["empty"] and empty["series"][0]["line"].startswith("M")


def test_bars_and_split() -> None:
    rows = charts.bars([("mail", 40), ("files", 10), ("zero", 0)], href=["/a", None, None])
    assert [r["pct"] for r in rows] == [100.0, 25.0, 0] and rows[0]["href"] == "/a"
    parts = charts.split([("ok", "ok", 90), ("errors", "err", 10)])
    assert parts[0]["pct"] == 90.0 and parts[1]["x"] > parts[0]["w"]
    assert charts.split([("ok", "ok", 0)]) == []
