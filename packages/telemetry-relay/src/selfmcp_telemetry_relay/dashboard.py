"""The owner's usage dashboard (ADR 0105): server-rendered HTML and SVG, no script.

Same visual language as the panel (ADR 0101, ``panel/charts.py``): one accent, a hairline
grid, y axes from zero, a 2 px line with a light wash, light and dark from the system.
CSP-safe: one ``<style>`` block allowed by its hash, no inline ``style`` attributes, no
script; hover values are SVG ``<title>`` elements. Links are relative (``?span=30d``), so
the page works under any prefix the front proxy mounts it at.
"""

from __future__ import annotations

import base64
import hashlib
import math
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime
from html import escape

from selfmcp_core.contracts.stats import (
    ACTIVE_BUCKETS,
    BUCKETS,
    CLIENT_FAMILIES,
    CONNECTOR_BUCKETS,
    HEARTBEAT_MODES,
)
from selfmcp_telemetry_relay.store import CollectorStore

SPANS = {"7d": 7, "30d": 30, "90d": 90}
W, H = 640, 200
LEFT, RIGHT, TOP, BOTTOM = 40, 12, 12, 26
FAMILY_NAMES = {"claude-code": "Claude Code", "claude-web": "Claude web / desktop",
                "codex": "Codex", "other": "Other clients"}

CSS = """
:root{--bg:#fff;--card:#fff;--soft:#f4f4f2;--ink:#1c1c1e;--muted:#6e6e73;--faint:#a3a3a7;
--line:#e8e8e6;--accent:#2563eb;--ok:#1f8a4c;--r:16px;color-scheme:light dark}
@media (prefers-color-scheme:dark){:root{--bg:#191919;--card:#1f1f1f;--soft:#262626;
--ink:#ededed;--muted:#9a9a9e;--faint:#6d6d70;--line:#2c2c2c;--accent:#7aa2ff;--ok:#4cc27f}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:14px/1.5 -apple-system,BlinkMacSystemFont,"Inter",system-ui,"Segoe UI",sans-serif}
main{max-width:1080px;margin:0 auto;padding:28px 16px 48px}
h1{font-size:22px;letter-spacing:-.02em;font-weight:650;margin:0 0 4px}
h2{font-size:15px;font-weight:600;margin:0 0 4px}
p{margin:0 0 10px}.muted{color:var(--muted)}.faint{color:var(--faint);font-size:12.5px}
a{color:var(--accent);text-decoration:none}
.tabs{display:flex;gap:2px;border-bottom:1px solid var(--line);margin:14px 0 18px}
.tab{padding:7px 12px;color:var(--muted);border-bottom:2px solid transparent;margin-bottom:-1px}
.tab[aria-current="page"]{color:var(--ink);border-color:var(--ink);font-weight:550}
.kpis{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));
margin:0 0 16px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:14px 16px}
.kpi b{display:block;font-size:26px;font-weight:650;letter-spacing:-.02em;
font-variant-numeric:tabular-nums}
.kpi span{color:var(--muted);font-size:12.5px}
.kpi.live b{color:var(--ok)}
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));
margin:0 0 16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);
padding:16px 18px;margin:0 0 16px;min-width:0}
.grid .card{margin:0}
svg.t{display:block;width:100%;height:auto;margin-top:6px}
svg.t text{font-size:11px;fill:var(--faint);font-family:inherit}
svg.t .yl{text-anchor:end}svg.t .xl{text-anchor:middle}svg.t .xl.xe{text-anchor:end}
svg.t .g{stroke:var(--line);stroke-width:1;shape-rendering:crispEdges}
svg.t .ln{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
svg.t .k-main{stroke:var(--accent)}svg.t .k-muted{stroke:var(--faint)}
svg.t .ar{fill:var(--accent);opacity:.1;stroke:none}
svg.t .hit{fill:transparent}svg.t .hit:hover{fill:var(--line);opacity:.6}
.legend{display:flex;flex-wrap:wrap;gap:14px;margin:4px 0 0;font-size:12.5px;color:var(--muted)}
.key::before{content:"";display:inline-block;width:10px;height:3px;border-radius:2px;
margin-right:6px;vertical-align:3px;background:var(--accent)}
.key.k-muted::before{background:var(--faint)}
ol.bl{list-style:none;padding:0;margin:8px 0 0;display:grid;gap:7px}
ol.bl li{display:grid;grid-template-columns:minmax(0,1fr) minmax(60px,45%) 64px;gap:10px;
align-items:center;font-size:13px}
ol.bl .lab{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
ol.bl svg{width:100%;height:10px;display:block}
.tr{fill:var(--soft)}.fl{fill:var(--accent)}
ol.bl .val{text-align:right;font-variant-numeric:tabular-nums;color:var(--muted);font-size:12.5px}
.empty{color:var(--muted);font-size:13px;margin:8px 0 0}
table{border-collapse:collapse;font-size:13px;margin-top:6px}
td,th{padding:4px 10px 4px 0;text-align:left}th{color:var(--muted);font-weight:500}
"""
STYLE_HASH = "sha256-" + base64.b64encode(hashlib.sha256(CSS.encode()).digest()).decode()
CSP = (f"default-src 'none'; style-src '{STYLE_HASH}'; base-uri 'none'; form-action 'none'; "
       "frame-ancestors 'none'")


def nice_max(top: float) -> tuple[float, float]:
    if top <= 0:
        return 4.0, 1.0
    raw = top / 4
    mag = 10 ** math.floor(math.log10(raw))
    step = mag
    for m in (1, 2, 2.5, 5, 10):
        step = m * mag
        if step >= raw:
            break
    if step < 1:
        step = 1.0
    return step * math.ceil(top / step - 1e-9), step


def _num(v: float) -> str:
    return str(int(v)) if v == int(v) else f"{v:.1f}"


def line_chart(labels: Sequence[str], series: Sequence[tuple[str, str, Sequence[int]]],
               title: str, *, ticks: Sequence[int] | None = None) -> str:
    """``series``: (name, kind main|muted, values). One y axis from zero; a hover title
    per x position lists every series."""
    n = len(labels)
    pw, ph = W - LEFT - RIGHT, H - TOP - BOTTOM
    top = max((v for _, _, vals in series for v in vals), default=0)
    ymax, step = nice_max(float(top))

    def x(i: int) -> float:
        return round(LEFT + (pw * i / (n - 1) if n > 1 else pw / 2), 1)

    def y(v: float) -> float:
        return round(TOP + ph - v / ymax * ph, 1)

    out = [f'<svg class="t" viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title)}">']
    k = 0
    while k * step <= ymax + 1e-9:
        gy = y(k * step)
        out.append(f'<line class="g" x1="{LEFT}" x2="{W - RIGHT}" y1="{gy}" y2="{gy}"/>'
                   f'<text class="yl" x="{LEFT - 6}" y="{gy + 4}">{_num(k * step)}</text>')
        k += 1
    every = max(1, math.ceil(n / 7))
    for i in ticks if ticks is not None else range(0, n, every):
        cls = "xl xe" if x(i) > W - RIGHT - 24 else "xl"  # keep the last label inside
        tick = labels[i].split(" ")
        lab = " ".join(tick[:2])  # "Dec 6" (hourly labels carry the hour after it)
        out.append(f'<text class="{cls}" x="{x(i)}" y="{H - 8}">{escape(lab)}</text>')
    for _name, kind, vals in reversed(series):
        pts = [(x(i), y(v)) for i, v in enumerate(vals)]
        if not pts:
            continue
        d = "M" + " L".join(f"{px},{py}" for px, py in pts)
        if kind == "main":
            out.append(f'<path class="ar" d="{d} L{pts[-1][0]},{y(0)} L{pts[0][0]},{y(0)} Z"/>')
        out.append(f'<path class="ln k-{kind}" d="{d}"/>')
    half = pw / max(n - 1, 1) / 2
    for i, lab in enumerate(labels):
        tip = lab + ": " + ", ".join(f"{name} {vals[i]}" for name, _, vals in series)
        out.append(f'<rect class="hit" x="{round(x(i) - half, 1)}" y="{TOP}" '
                   f'width="{round(2 * half, 1)}" height="{ph}"><title>{escape(tip)}</title>'
                   '</rect>')
    out.append("</svg>")
    if len(series) > 1:
        out.append('<p class="legend">' + "".join(
            f'<span class="key k-{kind}">{escape(name)}</span>' for name, kind, _ in series)
            + "</p>")
    if top <= 0:
        out.append('<p class="empty">No data in this period yet.</p>')
    return "".join(out)


def bar_list(counts: Counter[str], order: Sequence[str] | None = None,
             names: dict[str, str] | None = None, total: int | None = None,
             limit: int = 12) -> str:
    """Ranked horizontal bars; ``order`` keeps a fixed order (buckets) instead."""
    if not counts:
        return '<p class="empty">No data yet.</p>'
    if order is not None:
        items = [(k, counts.get(k, 0)) for k in order]
    else:
        items = counts.most_common(limit)
    peak = max(v for _, v in items) or 1
    rows = []
    for k, v in items:
        pct = round(max(v / peak * 100, 1.5 if v else 0), 1)
        share = f" · {round(v / total * 100)}%" if total else ""
        label = (names or {}).get(k, k)
        rows.append(f'<li><span class="lab">{escape(label)}</span><svg viewBox="0 0 100 10" '
                    'preserveAspectRatio="none" aria-hidden="true"><rect class="tr" x="0" '
                    f'y="0" width="100" height="10"/><rect class="fl" x="0" y="0" '
                    f'width="{pct}" height="10"/></svg><span class="val">{v}{share}</span>'
                    '</li>')
    return '<ol class="bl">' + "".join(rows) + "</ol>"


def _version_key(v: str) -> tuple[int, ...]:
    head = v.split("a")[0].split("b")[0].split("rc")[0].split(".dev")[0]
    try:
        return tuple(int(p) for p in head.split("."))
    except ValueError:
        return (0,)


def _day(d: date) -> str:
    return f"{d:%b} {d.day}"


def _pct(kept: int, total: int) -> str:
    return f"{round(kept / total * 100)}%" if total else "–"


def render(store: CollectorStore, now: datetime, span: str) -> str:
    days_n = SPANS.get(span, 30)
    span = span if span in SPANS else "30d"
    o = store.overview(now)
    per = store.per_day(now, days_n)
    days = store.days(now, days_n)
    day_labels = [_day(d) for d in days]
    online_hours = 7 * 24 if days_n == 7 else 30 * 24
    hours = store.online_hours(now, online_hours)
    if days_n == 7:
        on_labels = [f"{h:%b} {h.day} {h:%H}:00" for h, _ in hours]
        on_vals = [v for _, v in hours]
        on_tick: list[int] | None = [i for i, (h, _) in enumerate(hours) if h.hour == 0]
        on_caption = "Installs that sent a heartbeat in each UTC hour, last 7 days."
    else:
        peak: dict[date, int] = {}
        for h, v in hours:
            peak[h.date()] = max(peak.get(h.date(), 0), v)
        on_days = sorted(peak)
        on_labels = [_day(d) for d in on_days]
        on_vals = [peak[d] for d in on_days]
        on_tick = None
        on_caption = ("Highest number of installs online in any one hour of each day, "
                      "last 30 days (hourly detail is kept 35 days).")
    br = store.breakdown(now, 7)
    active7 = sum(br["mode"].values())
    r7, r30 = store.retention(now, 7), store.retention(now, 30)
    facets = store.report_facets(now, 7)
    versions = Counter(dict(sorted(br["version"].items(), key=lambda kv: _version_key(kv[0]),
                                   reverse=True)))
    tabs = "".join(
        f'<a class="tab" href="?span={k}"{" aria-current=page" if k == span else ""}>'
        f"{k}</a>" for k in SPANS)

    def kpi(value: int | str, label: str, cls: str = "") -> str:
        return f'<div class="kpi {cls}"><b>{value}</b><span>{escape(label)}</span></div>'

    def card(title: str, caption: str, body: str) -> str:
        return (f'<section class="card"><h2>{escape(title)}</h2>'
                f'<p class="faint">{escape(caption)}</p>{body}</section>')

    parts = [
        "<!doctype html><html lang=en><head><meta charset=utf-8>",
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta name="robots" content="noindex">',
        f"<title>SelfMCP usage</title><style>{CSS}</style></head><body><main>",
        "<h1>SelfMCP usage</h1>",
        '<p class="muted">Anonymous heartbeats and daily reports from servers that left '
        "statistics on. A server that turned them off, or a new install id after a "
        "rotation, is not linked to anything. Times are UTC.</p>",
        f'<nav class="tabs">{tabs}</nav>',
        '<div class="kpis">',
        kpi(o.online, "online now (heartbeat in the last 70 min)", "live"),
        kpi(o.installs, "installs seen, all time"),
        kpi(o.new_today, "new installs today"),
        kpi(o.dau, "active today (DAU)"),
        kpi(o.wau, "active in 7 days (WAU)"),
        kpi(o.mau, "active in 30 days (MAU)"),
        "</div>",
        card("Online", on_caption,
             line_chart(on_labels, [("online", "main", on_vals)], "Installs online",
                        ticks=on_tick)),
        card("Installs per day",
             f"Active = sent at least one heartbeat that UTC day. New = first heartbeat of "
             f"an install id. Last {days_n} days.",
             line_chart(day_labels, [("active", "main", per["active"]),
                                     ("new", "muted", per["new"])], "Installs per day")),
        '<div class="grid">',
        card("Versions in use", f"Installs active in the last 7 days ({active7}), by the "
             "version of their latest heartbeat.", bar_list(versions, total=active7)),
        card("Modes", "Installs active in the last 7 days.",
             bar_list(br["mode"], HEARTBEAT_MODES, total=active7)),
        card("AI clients", "Installs whose server was used by each kind of client at least "
             "once in the last 7 days.",
             bar_list(br["client_families"], CLIENT_FAMILIES, FAMILY_NAMES, total=active7)),
        card("Connectors installed", "Latest heartbeat of each install active in 7 days.",
             bar_list(br["connectors"], CONNECTOR_BUCKETS, total=active7)),
        card("AI clients in an hour", "Highest bucket of the latest active day, per install.",
             bar_list(br["active_clients"], ACTIVE_BUCKETS, total=active7)),
        card("Tool calls in an hour", "Highest bucket of the latest active day, per install.",
             bar_list(br["calls"], BUCKETS, total=active7)),
        "</div>",
        card("Retention",
             "Of the installs first seen at least N days ago: how many sent a heartbeat N "
             "or more days after their first one. Small numbers swing a lot.",
             "<table><tr><th>After</th><th>Installs old enough</th><th>Still reporting</th>"
             "<th>Share</th></tr>"
             f"<tr><td>7 days</td><td>{r7[0]}</td><td>{r7[1]}</td><td>{_pct(r7[1], r7[0])}"
             "</td></tr>"
             f"<tr><td>30 days</td><td>{r30[0]}</td><td>{r30[1]}</td>"
             f"<td>{_pct(r30[1], r30[0])}</td></tr></table>"),
        card("Daily reports", f"Reports received per day (one per server per day, id "
             f"changes daily). Last {days_n} days.",
             line_chart(day_labels, [("reports", "main", per["reports"])], "Daily reports")),
        '<div class="grid">',
        card("Operating systems", "Daily reports of the last 7 days.",
             bar_list(facets.get("os_bucket", Counter()))),
        card("Built-in modules on", "Daily reports of the last 7 days.",
             bar_list(facets.get("modules", Counter()))),
        card("Catalog connectors", "Published allow-list only; daily reports, last 7 days.",
             bar_list(facets.get("catalog", Counter()))),
        "</div>",
        '<p class="faint">Raw daily reports are kept 90 days, hourly heartbeats 35 days, '
        "per-day heartbeat rows 400 days. No IP address is stored. Generated "
        f"{now:%Y-%m-%d %H:%M} UTC.</p>",
        "</main></body></html>",
    ]
    return "".join(parts)
