"""Chart geometry for the panel (ADR 0101). Everything is computed here and drawn as plain
SVG by ``_chart.html``, so a chart reads without script; ``panel.js`` only adds the hover
layer (crosshair + one tooltip listing every series). No inline styles: the CSP allows
the stylesheet only, so sizes are SVG attributes and colours are CSS classes.

Rules (dataviz practice): one y axis that starts at zero, recessive hairline grid, a 2 px
line with a light area wash for the main series, status colour only for errors, a legend
when there are two or more series, a table view for every chart."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

W, H = 640, 220
LEFT, RIGHT, TOP, BOTTOM = 44, 14, 14, 28


@dataclass(frozen=True)
class Series:
    key: str
    name: str  # translated by the caller
    values: Sequence[float]
    kind: str = "main"  # main (accent, area wash) | err (status red) | muted


def nice_max(top: float) -> tuple[float, float]:
    """A round axis maximum and its step (4 steps or fewer) for values up to ``top``."""
    if top <= 0:
        return 4.0, 1.0
    raw = top / 4
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        step = m * mag
        if step >= raw:
            break
    if step < 1 and top >= 1:
        step = 1.0
    return step * math.ceil(top / step - 1e-9), step


def compact(n: float) -> str:
    """1234 -> 1.2k, 2500000 -> 2.5M, 12.5 -> 12.5, 3.0 -> 3."""
    a = abs(n)
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if a >= div:
            v = n / div
            return (f"{v:.1f}".rstrip("0").rstrip(".")) + suffix
    if n == int(n):
        return str(int(n))
    return f"{n:.1f}"


def day_label(d: date) -> str:
    return f"{d:%b} {d.day}"


def time_chart(days: Sequence[date], series: Sequence[Series], *, unit: str = "",
               w: int = W, h: int = H) -> dict[str, Any]:
    """A line/area chart over days. Returns the drawing (paths, grid, ticks) and the
    points the hover layer reads (``points``: x, label and one value per series)."""
    n = len(days)
    pw, ph = w - LEFT - RIGHT, h - TOP - BOTTOM
    top = max((v for s in series for v in s.values), default=0)
    ymax, step = nice_max(float(top))

    def x(i: int) -> float:
        return round(LEFT + (pw * i / (n - 1) if n > 1 else pw / 2), 1)

    def y(v: float) -> float:
        return round(TOP + ph - (float(v) / ymax) * ph, 1)

    grid = []
    k = 0
    while k * step <= ymax + 1e-9:
        val = k * step
        grid.append({"y": y(val), "label": compact(val) + (unit if val else "")})
        k += 1
    every = max(1, math.ceil(n / 7))
    xticks: list[dict[str, Any]] = [{"x": x(i), "label": day_label(d)} for i, d in enumerate(days)
              if i % every == 0 or i == n - 1]
    if len(xticks) >= 2 and float(xticks[-1]["x"]) - float(xticks[-2]["x"]) < pw / 9:
        xticks.pop(-2)  # the last label would collide with the one before
    drawn = []
    for s in series:
        pts = [(x(i), y(v)) for i, v in enumerate(s.values)]
        line = "M" + " L".join(f"{px},{py}" for px, py in pts) if pts else ""
        area = ""
        if s.kind == "main" and pts:
            base = y(0)
            area = f"{line} L{pts[-1][0]},{base} L{pts[0][0]},{base} Z"
        drawn.append({"key": s.key, "name": s.name, "kind": s.kind, "line": line,
                      "area": area, "last": pts[-1] if pts else None,
                      "total": sum(s.values)})
    points = [{"x": x(i), "label": day_label(d) + f" {d.year}",
               "v": [compact(s.values[i]) + unit for s in series],
               "y": [y(s.values[i]) for s in series]} for i, d in enumerate(days)]
    return {"w": w, "h": h, "left": LEFT, "right": w - RIGHT, "top": TOP,
            "base": y(0), "grid": grid, "xticks": xticks, "series": drawn,
            "points": points, "names": [s.name for s in series],
            "kinds": [s.kind for s in series], "empty": top <= 0,
            "rows": [(day_label(d), [compact(s.values[i]) + unit for s in series])
                     for i, d in enumerate(days)]}


def bars(rows: Sequence[tuple[str, float]], *, href: Sequence[str | None] | None = None,
         ) -> list[dict[str, Any]]:
    """Horizontal bars for a ranked list (top tools, top MCPs): width in percent of the
    largest value, the value printed at the tip by the template."""
    top = max((v for _, v in rows), default=0) or 1
    out = []
    for i, (label, v) in enumerate(rows):
        out.append({"label": label, "value": v, "text": compact(v),
                    "pct": round(max(v / top * 100, 1.5 if v else 0), 1),
                    "href": href[i] if href else None})
    return out


def split(parts: Sequence[tuple[str, str, float]]) -> list[dict[str, Any]]:
    """One whole split into parts (ok / errors): x and width in percent, a 2 % gap
    between parts. ``parts``: (key, kind, value)."""
    total = sum(v for _, _, v in parts)
    if total <= 0:
        return []
    visible = [(k, kind, v) for k, kind, v in parts if v > 0]
    gap = 1.0 if len(visible) > 1 else 0.0
    room = 100 - gap * (len(visible) - 1)
    out, at = [], 0.0
    for k, kind, v in visible:
        width = max(room * v / total, 0.8)
        out.append({"key": k, "kind": kind, "x": round(at, 2), "w": round(width, 2),
                    "value": v, "text": compact(v), "pct": round(v / total * 100, 1)})
        at += width + gap
    return out
