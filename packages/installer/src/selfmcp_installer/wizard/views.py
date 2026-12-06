"""Screen-specific pieces of the wizard (no script, CSS only): the file tree, folded
"Show details" groups, status lists, size bars, text previews, suggestion rows and the
last screen. ``render.render_form`` hands a form here when one of its fields has a
``view`` or a ``group``; everything else stays in ``render.py``.

Inline ``style`` attributes are refused by the page's CSP, so widths come from classes
(``w0`` .. ``w20`` = 0..100% in steps of 5).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from html import escape

from selfmcp_installer.contracts.ui import AnswerValue, Choice, Form, FormField, Item

CSS = """
:root{--warn:#b45309;--warn-soft:#fdf4e7}
@media (prefers-color-scheme:dark){:root{--warn:#f0a63a;--warn-soft:#33260f}}
details.more{margin:16px 0 0;border-top:1px solid var(--line);padding-top:12px}
details.more>summary{cursor:pointer;font-weight:600;color:var(--accent);list-style:none;
display:flex;align-items:center;gap:6px}
details.more>summary::-webkit-details-marker,.tn summary::-webkit-details-marker{display:none}
details.more>summary::before,.tn summary::before{content:"";width:6px;height:6px;
border:solid currentColor;border-width:0 1.6px 1.6px 0;transform:rotate(-45deg);
transition:transform .15s;margin-right:2px;flex:none}
details.more[open]>summary::before,.tn details[open]>summary::before{transform:rotate(45deg)}
details.more>.inner{margin-top:8px}
.vhelp{color:var(--muted);font-size:13px;margin:6px 0 8px;white-space:pre-line}
.tree{font-size:14px;margin-top:4px}
.tn{position:relative;padding-left:24px;margin:2px 0}
.tn>input{position:absolute;left:0;top:5px;margin:0}
.tn summary{cursor:pointer;list-style:none;display:flex;align-items:center;gap:8px;
padding:3px 0;color:var(--muted)}
.tn summary .tname{color:var(--ink);font-weight:600}
.tkids{padding-left:6px;border-left:1px solid var(--line);margin-left:3px}
.tf{display:flex;align-items:center;gap:8px;font-weight:400;margin:0;padding:2px 0 2px 24px;
position:relative}
.tf input{position:absolute;left:0;top:5px;margin:0}
.tf .tname{overflow-wrap:anywhere}
.tmeta{color:var(--muted);font-size:12.5px;white-space:nowrap;margin-left:auto;
font-variant-numeric:tabular-nums}
.tn:has(>input:not(:checked))>details>summary .tname,.tf:has(input:not(:checked)) .tname{
text-decoration:line-through;color:var(--muted)}
.tn:has(>input:not(:checked))>details>.tkids{opacity:.45}
.card>input[type=hidden]+.prow{border-top:0;padding-top:4px}
.card>input[type=hidden]+details.more{border-top:0;margin-top:0;padding-top:0}
.fhead{font:12.5px var(--mono);color:var(--muted);padding:14px 0 2px;
overflow-wrap:anywhere}
.fhead+.prow{border-top:0;padding-top:4px}
.tright{margin-left:auto;display:flex;align-items:center;gap:10px}
.tright .tmeta,.tf .tmeta{min-width:92px;text-align:right}
.tright .tmeta{margin-left:0}
.plainlist{list-style:none;margin:6px 0 0;padding:0;columns:2 240px;column-gap:28px}
.plainlist li{display:flex;gap:10px;padding:5px 0;border-bottom:1px solid var(--line);
break-inside:avoid;font-size:14px}
.plainlist .lbl{font-weight:600}
.vhead{margin-top:16px}
.status.plain li{display:block}
.bar{display:inline-block;width:72px;height:6px;border-radius:3px;background:var(--soft);
overflow:hidden;flex:none}
.bar>i{display:block;height:100%;background:var(--accent);border-radius:3px}
.bars{list-style:none;margin:10px 0 0;padding:0}
.bars li{display:grid;grid-template-columns:minmax(0,1fr) 120px auto;gap:10px;
align-items:center;padding:3px 0;font-size:14px}
.bars li .bar{width:100%;height:8px}
.bars .tmeta{margin:0}
.status{list-style:none;margin:8px 0 0;padding:0}
.status li{display:flex;gap:10px;align-items:baseline;padding:7px 0;
border-top:1px solid var(--line)}
.status li:first-child{border-top:0}
.status .dot{width:9px;height:9px;border-radius:50%;flex:none;background:var(--line);
transform:translateY(1px)}
.status .s-ok .dot{background:var(--ok)}.status .s-now .dot{background:var(--accent);
box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 25%,transparent)}
.status .s-later .dot,.status .s-issue .dot{background:var(--warn)}
.status .lbl{font-weight:600}.status .det{color:var(--muted);font-size:13px}
.status .st{margin-left:auto;font-size:12.5px;color:var(--muted);white-space:nowrap}
.status .s-ok .st{color:var(--ok)}.status .s-later .st,.status .s-issue .st{color:var(--warn)}
pre.preview{font:12.5px/1.5 var(--mono);background:var(--soft);border-radius:var(--r);
padding:12px 14px;white-space:pre-wrap;overflow-wrap:anywhere;margin:6px 0 0;
max-height:520px;overflow:auto}
.pick .desc{font-size:13.5px;margin-top:1px}
.pick .why b{font-weight:600;color:var(--ink)}
.prow.pick:has(input[value=skip]:checked) .name{text-decoration:line-through;
color:var(--muted)}
.mask{font:12.5px var(--mono);letter-spacing:.08em;color:var(--muted)}
""" + "".join(f".w{i}{{width:{i * 5}%}}" for i in range(21)) + """
/* the last screen */
@keyframes up{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
@keyframes draw{from{stroke-dashoffset:40}to{stroke-dashoffset:0}}
@keyframes pop{0%{transform:scale(.6);opacity:0}70%{transform:scale(1.06)}
100%{transform:scale(1);opacity:1}}
@keyframes ring{from{box-shadow:0 0 0 0 color-mix(in srgb,var(--ok) 35%,transparent)}
to{box-shadow:0 0 0 18px transparent}}
.fin>*{animation:up .5s ease-out both}
.fin>:nth-child(2){animation-delay:.08s}.fin>:nth-child(3){animation-delay:.16s}
.fin>:nth-child(4){animation-delay:.24s}.fin>:nth-child(5){animation-delay:.32s}
.fin>:nth-child(n+6){animation-delay:.4s}
.hero{text-align:center;padding:14px 0 4px}
.seal{width:64px;height:64px;border-radius:50%;margin:0 auto 14px;display:grid;
place-items:center;background:var(--ok);color:#fff;
animation:pop .55s cubic-bezier(.2,.9,.3,1.2) both,ring 1.4s .5s ease-out 2}
.seal svg{width:30px;height:30px;stroke:currentColor;fill:none;stroke-width:2.6;
stroke-linecap:round;stroke-linejoin:round}
.seal path{stroke-dasharray:40;animation:draw .5s .35s ease-out both}
.hero h1{font-size:30px;letter-spacing:-.03em;margin:0 0 8px}
.hero p{color:var(--muted);margin:0 auto;max-width:480px}
.link{margin:22px auto 0;max-width:520px;text-align:left}
.link .k{font-size:12.5px;color:var(--muted);font-weight:600;text-transform:uppercase;
letter-spacing:.06em}
.link code.value{font-size:15px;padding:12px 14px;margin-top:6px;border-style:solid;
background:var(--card);cursor:text;color:var(--ink)}
.link .hint{font-size:12.5px;color:var(--muted);margin-top:6px}
.cta{display:inline-block;margin-top:18px;padding:11px 22px;border-radius:var(--r);
background:var(--accent);color:#fff;font-weight:600}
.cta:hover{text-decoration:none;filter:brightness(1.08)}
.nums{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:24px 0}
@media (max-width:560px){.nums{grid-template-columns:repeat(2,minmax(0,1fr))}}
.num{background:var(--card);box-shadow:var(--shadow);border-radius:var(--r-lg);
padding:14px 14px 12px}
.num b{display:block;font-size:28px;font-weight:650;letter-spacing:-.03em;
font-variant-numeric:tabular-nums;line-height:1.1}
.num span{font-size:13px;color:var(--muted)}
.try li{list-style:none;margin:10px 0}.try{padding:0;margin:8px 0 0}
.try code.value{font:15px/1.45 -apple-system,BlinkMacSystemFont,"Inter",system-ui,
sans-serif;color:var(--ink);word-break:normal;border-style:solid;background:var(--soft);
border-color:transparent;padding:11px 14px}
.fin .sec p{margin:0}
details.report>summary{list-style:none;display:flex;align-items:center;gap:8px}
details.report>summary::-webkit-details-marker{display:none}
details.report>summary::before{content:"";width:6px;height:6px;border:solid currentColor;
border-width:0 1.6px 1.6px 0;transform:rotate(-45deg);transition:transform .15s}
details.report[open]>summary::before{transform:rotate(45deg)}
details.report .card{box-shadow:none;padding:0;margin:10px 0}
.try .hint{font-size:12.5px;color:var(--muted);margin-top:4px}
.attn{background:var(--warn-soft);box-shadow:none}
.attn h2{color:var(--warn)}
.calm{color:var(--muted)}
details.report>summary{cursor:pointer;font-weight:600}
details.report[open]>summary{margin-bottom:10px}
@media (prefers-reduced-motion:reduce){.fin>*,.seal,.seal path{animation:none}}
"""


def _w(n: int, top: int) -> str:
    """Width class for ``n`` out of ``top`` (at least a sliver when n > 0)."""
    if top <= 0 or n <= 0:
        return "w0"
    return f"w{max(1, round(20 * n / top))}"


# ------------------------------------------------------------------ pieces

def _help(f: FormField) -> str:
    return f'<div class="vhelp">{escape(f.help)}</div>' if f.help else ""


def render_tree(f: FormField, chosen: set[str]) -> str:
    """A ``multi_choice`` as nested folders (``Choice.parent``) with a checkbox per
    folder and per file. Unticking a folder leaves everything in it here; the folder's
    own box wins over the boxes inside (no script needed)."""
    kids: dict[str | None, list[Choice]] = {}
    folders = {c.parent for c in f.choices if c.parent}
    for c in f.choices:
        kids.setdefault(c.parent, []).append(c)
    name = escape(f.name)

    def box(c: Choice) -> str:
        on = " checked" if c.value in chosen else ""
        return (f'<input type="checkbox" name="{name}" value="{escape(c.value)}"{on} '
                f'aria-label="Move {escape(c.label)}">')

    def node(c: Choice, depth: int, top: int) -> str:
        meta = f'<span class="tmeta">{escape(c.hint)}</span>' if c.hint else ""
        if c.value not in folders:
            return (f'<label class="tf">{box(c)}<span class="tname">{escape(c.label)}'
                    f"</span>{meta}</label>")
        inner = kids.get(c.value, [])
        big = max((k.weight or 0 for k in inner), default=0)
        bar = (f'<span class="bar"><i class="{_w(c.weight or 0, top)}"></i></span>'
               if c.weight is not None and top else "")
        body = "".join(node(k, depth + 1, big) for k in inner)
        opened = " open" if depth == 0 and len(kids.get(None, [])) <= 3 else ""
        return (f'<div class="tn">{box(c)}<details{opened}><summary><span class="tname">'
                f'{escape(c.label)}</span><span class="tright">{bar}{meta}</span></summary>'
                f'<div class="tkids">{body}</div></details></div>')

    roots = kids.get(None, [])
    top = max((c.weight or 0 for c in roots), default=0)
    return (f'<fieldset><legend>{escape(f.label)}</legend>{_help(f)}'
            f'<div class="tree">{"".join(node(c, 0, top) for c in roots)}</div></fieldset>')


_STATE_WORD = {"ok": "Done", "now": "Now", "next": "Next", "later": "Later",
               "issue": "Needs you"}


def render_items(f: FormField) -> str:
    head = (f'<div class="vhead"><b>{escape(f.label)}</b></div>'
            if f.label and f.label != "-" else "")
    if f.view == "bars":
        top = max((i.weight or 0 for i in f.items), default=0)
        lis = "".join(
            f'<li><span>{escape(i.label)}</span><span class="bar"><i class="'
            f'{_w(i.weight or 0, top)}"></i></span><span class="tmeta">'
            f'{escape(i.detail or "")}</span></li>' for i in f.items)
        return f'<div>{head}<ul class="bars">{lis}</ul>{_help(f)}</div>'
    if all(i.state is None for i in f.items):  # a plain list: name left, detail right
        rows = "".join(f'<li><span class="lbl">{escape(i.label)}</span><span class="tmeta">'
                       f'{escape(i.detail or "")}</span></li>' for i in f.items)
        return f'<div>{head}{_help(f)}<ul class="plainlist">{rows}</ul></div>'
    items: list[str] = []
    for i in f.items:
        st = i.state or "next"
        det = f'<div class="det">{escape(i.detail)}</div>' if i.detail else ""
        items.append(f'<li class="s-{st}"><span class="dot"></span><div><span class="lbl">'
                     f'{escape(i.label)}</span>{det}</div><span class="st">'
                     f"{_STATE_WORD[st]}</span></li>")
    return f'<div>{head}{_help(f)}<ul class="status">{"".join(items)}</ul></div>'


def render_preview(f: FormField) -> str:
    text = f.default if isinstance(f.default, str) else ""
    return (f'<div><label>{escape(f.label)}</label>{_help(f)}'
            f'<pre class="preview">{escape(text)}</pre></div>')


def render_pick(f: FormField, chosen: set[str]) -> str:
    """One choice as a row: name (app muted), first help line as what it is, the rest
    muted (the suggestion and why), and a segmented control. Labels "Name (App)"."""
    title, app = f.label, ""
    if f.label.endswith(")") and " (" in f.label:
        title, app = f.label[:-1].rsplit(" (", 1)
    name = escape(f.name)
    lines = (f.help or "").split("\n")
    desc = f'<div class="desc">{_rich_mask(lines[0])}</div>' if lines[0] else ""
    rest = "\n".join(lines[1:]).strip()
    why = f'<div class="why">{_strong_lead(rest)}</div>' if rest else ""
    app_html = f' <span class="app">{escape(app)}</span>' if app else ""
    opts = []
    for c in f.choices:
        on = " checked" if c.value in chosen else ""
        off = " disabled" if c.disabled else ""
        tip = f' title="{escape(c.hint)}"' if c.hint else ""
        opts.append(f'<label{tip}><input type="radio" name="{name}" value="'
                    f'{escape(c.value)}"{on}{off}>{escape(c.label)}</label>')
    return (f'<div class="prow pick" role="radiogroup" aria-labelledby="f-{name}">'
            f'<div class="what"><div id="f-{name}"><span class="name">{escape(title)}'
            f"</span>{app_html}</div>{desc}{why}</div>"
            f'<span class="seg">{"".join(opts)}</span></div>')


def _rich_mask(text: str) -> str:
    """A masked value line: the dots in the mono style."""
    if text.startswith("•"):
        dots, _, tail = text.partition(" ")
        return f'<span class="mask">{escape(dots)}</span> {escape(tail)}'
    return escape(text)


def _strong_lead(text: str) -> str:
    """"Suggested: Server. Why" -> the lead in bold."""
    head, sep, tail = text.partition(". ")
    if head.startswith("Suggested:") and sep:
        return f"<b>{escape(head)}.</b> {escape(tail)}"
    return escape(text)


def _chosen(f: FormField, keep: Mapping[str, AnswerValue]) -> set[str]:
    picked = keep.get(f.name, f.default)
    return {picked} if isinstance(picked, str) else set(picked or ())  # type: ignore[arg-type]


def render_one(f: FormField, form: Form, keep: Mapping[str, AnswerValue],
               slots: Mapping[str, int]) -> str:
    from selfmcp_installer.wizard import render

    if f.view and f.show_when is not None and f.show_when in slots:
        inner = render_one(f.model_copy(update={"show_when": None}), form, keep, slots)
        return f'<div class="cond cd{slots[f.show_when]}">{inner}</div>'
    if f.view == "tree" and f.kind == "multi_choice":
        return render_tree(f, _chosen(f, keep))
    if f.view in ("status", "bars"):
        return render_items(f)
    if f.view == "preview":
        return render_preview(f)
    if f.view == "file":
        return f'<div class="fhead">{escape(f.label)}</div>'
    if f.view == "pick" and f.kind == "choice":
        return render_pick(f, _chosen(f, keep))
    if form.layout == "rows" and f.kind == "choice":
        return render.render_row(f, keep=keep)
    return render.render_field(f, keep=keep, slots=slots)


def render_fields(form: Form, *, keep: Mapping[str, AnswerValue] | None = None,
                  slots: Mapping[str, int] | None = None) -> str:
    """Every field in order; a run of fields with one ``group`` goes into one folded
    "details" block titled by the group (closed: the summary above it is the screen)."""
    keep = keep or {}
    slots = slots or {}
    out: list[str] = []
    i = 0
    fields = form.fields
    while i < len(fields):
        g = fields[i].group
        if g is None:
            out.append(render_one(fields[i], form, keep, slots))
            i += 1
            continue
        run: list[FormField] = []
        while i < len(fields) and fields[i].group == g:
            run.append(fields[i])
            i += 1
        body = "".join(render_one(f, form, keep, slots) for f in run)
        rows = " rows" if any(f.view == "pick" for f in run) else ""
        out.append(f'<details class="more"><summary>{escape(g)}</summary>'
                   f'<div class="inner{rows}">{body}</div></details>')
    return "".join(out)


# ------------------------------------------------------------------ last screen

@dataclass(frozen=True)
class Finale:
    """What the last screen shows (names and counts only, never a value)."""

    server_url: str | None = None  # https://<host>/mcp: the one link for every AI app
    panel_url: str | None = None
    numbers: tuple[tuple[int, str], ...] = ()  # (number, label)
    prompts: tuple[str, ...] = ()
    attention: tuple[Item, ...] = ()
    undo: tuple[str, str] = ("", "")  # (command, what it does)
    copy_keys: str = "Cmd+C"
    headline: str = "Your SelfMCP is live"
    lead: str = ("Your notes, passwords and AI tools now live on your own server. Every AI "
                 "app you connect shares the same memory.")
    extra: tuple[str, ...] = field(default=())


def _check_svg() -> str:
    return ('<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">'
            '<path d="M5 12.5l4.5 4.5L19 7.5"/></svg>')


def render_finale(fin: Finale, lines: Sequence[str]) -> str:
    from selfmcp_installer.wizard import render

    link = ""
    if fin.server_url:
        link = (f'<div class="link"><div class="k">Your server</div>'
                f'<code class="value" tabindex="0">{escape(fin.server_url)}</code>'
                f'<div class="hint">Click the address once to select it, then press '
                f"{escape(fin.copy_keys)} to copy. It is the only link any AI app needs."
                "</div></div>")
    cta = (f'<a class="cta" href="{escape(fin.panel_url)}" target="_blank" '
           f'rel="noopener noreferrer">Open your panel</a>' if fin.panel_url else "")
    hero = (f'<section class="hero"><div class="seal">{_check_svg()}</div>'
            f"<h1>{escape(fin.headline)}</h1><p>{escape(fin.lead)}</p>{link}{cta}</section>")
    nums = ""
    if fin.numbers:
        nums = '<div class="nums">' + "".join(
            f'<div class="num"><b>{n}</b><span>{escape(label)}</span></div>'
            for n, label in fin.numbers) + "</div>"
    tries = ""
    if fin.prompts:
        lis = "".join(f'<li><code class="value">{escape(p)}</code></li>'
                      for p in fin.prompts)
        tries = ('<div class="card"><h2>Try it now</h2><p class="help">Open a new chat in '
                 "Claude Code (or any app you connected) and paste one of these:</p>"
                 f'<ul class="try">{lis}</ul></div>')
    if fin.attention:
        lis = "".join(f"<li><b>{escape(i.label)}</b>"
                      + (f"<div class=\"det\">{render._rich(i.detail)}</div>"
                         if i.detail else "") + "</li>" for i in fin.attention)
        attn = ('<div class="card attn"><h2>When you have a minute</h2>'
                f'<ul class="status plain">{lis}</ul></div>')
    else:
        attn = '<p class="calm">Nothing needs your attention.</p>'
    undo = ""
    if fin.undo[0]:
        undo = ('<div class="card"><div class="sec"><svg class="i" viewBox="0 0 24 24" '
                'aria-hidden="true"><path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 '
                '0 0 1 0 11H11"/></svg><div class="body"><h2>Changed your mind?</h2>'
                f"<p>Run <code>{escape(fin.undo[0])}</code> in a terminal: it "
                f"{escape(fin.undo[1])}</p></div></div></div>")
    report = ""
    if lines:
        report = ('<details class="card report"><summary>Full report</summary>'
                  f"{render.render_summary(lines)}<p class=\"muted\">Also saved in "
                  "<code>~/.selfmcp/summary.md</code>.</p></details>")
    return f'<div class="fin">{hero}{nums}{tries}{attn}{undo}{report}</div>'
