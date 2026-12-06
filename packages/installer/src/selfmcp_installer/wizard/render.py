"""HTML for the local wizard: a ``Form`` (contract data) to a page and a posted page back
to ``Answers``. No JavaScript; one inline style block allowed by a per-response nonce."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from html import escape
from typing import Any

from pydantic import SecretStr

from selfmcp_core.brand import BRAND_CSS, FAVICON_LINK, brand_html
from selfmcp_installer.contracts.ui import Answers, AnswerValue, Form, FormField
from selfmcp_installer.wizard import views

CSS = """
:root{--bg:#fff;--card:#fff;--soft:#f4f4f2;--ink:#1c1c1e;--muted:#6e6e73;--line:#e8e8e6;
--accent:#2563eb;--btn:#1c1c1e;--btn-ink:#fff;--bad:#c4302b;--bad-soft:#fdecea;--ok:#1f8a4c;
--r:10px;--r-lg:16px;--shadow:0 1px 2px rgba(0,0,0,.04),0 0 0 1px var(--line);
--mono:"SF Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#191919;--card:#1f1f1f;--soft:#262626;
--ink:#ededed;--muted:#9a9a9e;--line:#2c2c2c;--accent:#7aa2ff;--btn:#ededed;
--btn-ink:#151515;--bad:#ef6b66;--bad-soft:#3a1716;--ok:#4cc27f}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);padding:40px 16px 48px;
font:15px/1.55 -apple-system,BlinkMacSystemFont,"SF Pro Text","Inter",system-ui,"Segoe UI",
sans-serif;-webkit-font-smoothing:antialiased}
main{max-width:620px;margin:0 auto}
h1{font-size:22px;letter-spacing:-.02em;font-weight:650;margin:0 0 10px}
h2{font-size:15px;font-weight:600;margin:16px 0 6px}h2:first-child{margin-top:0}
.muted{color:var(--muted)}
.card{background:var(--card);border-radius:var(--r-lg);box-shadow:var(--shadow);
padding:18px 20px;margin:18px 0}
label{display:block;font-weight:600;margin-top:14px}
.help{color:var(--muted);font-size:14px;margin:2px 0 6px;white-space:pre-line}
input[type=text],input[type=password]{width:100%;padding:9px 11px;font:inherit;
border:1px solid var(--line);border-radius:var(--r);background:var(--bg);color:var(--ink)}
input:focus{outline:2px solid var(--accent);outline-offset:1px}
.opt{font-weight:400;display:flex;gap:9px;align-items:flex-start;margin:6px 0;
padding:8px 10px;border-radius:var(--r);background:var(--soft)}
fieldset{border:0;padding:0;margin:14px 0 0;min-width:0}
legend{font-weight:600;padding:0;margin:0}
legend+.help{margin-top:2px}
.cond{display:none}
form:has(.rv0:checked) .cd0,form:has(.rv1:checked) .cd1,form:has(.rv2:checked) .cd2,
form:has(.rv3:checked) .cd3{display:block}
@supports not selector(:has(*)){.cond{display:block}}
.rows{margin:2px 0 0}
.prow{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;padding:11px 0;
border-top:1px solid var(--line)}
.prow:first-child{border-top:0;padding-top:4px}
.prow .what{flex:1;min-width:210px}
.prow .name{font-weight:600}.prow .app{color:var(--muted);font-weight:400}
.prow .why{color:var(--muted);font-size:13px;line-height:1.4;margin-top:1px}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:8px;overflow:hidden;
flex:none}
.seg label{margin:0;padding:5px 12px;font-size:13px;font-weight:500;color:var(--muted);
cursor:pointer;border-left:1px solid var(--line);display:flex;gap:6px;align-items:center}
.seg label:first-child{border-left:0}
.seg label:has(input:checked){background:var(--ink);color:var(--bg)}
.seg label:has(input:disabled){cursor:not-allowed;opacity:.45;text-decoration:line-through}
.seg label:has(input:focus-visible){outline:2px solid var(--accent);outline-offset:-2px}
@supports selector(:has(*)){.seg input{position:absolute;opacity:0;pointer-events:none}}
svg.i{width:16px;height:16px;flex:none;stroke:currentColor;fill:none;stroke-width:1.7;
stroke-linecap:round;stroke-linejoin:round;vertical-align:-3px}
.ready{display:flex;align-items:center;gap:10px}
.ready svg.i{width:26px;height:26px;color:var(--ok)}
.sec{display:flex;gap:12px;padding:14px 0;border-top:1px solid var(--line)}
.sec:first-child{border-top:0;padding-top:0}.sec:last-child{padding-bottom:0}
.sec>svg.i{width:18px;height:18px;color:var(--muted);margin-top:2px}
.sec h2{margin:0 0 4px}.sec .body{min-width:0;flex:1}
.sec ul{margin:0;padding-left:18px}.sec li{margin:2px 0}
.sec .note{color:var(--muted);font-size:13px;margin:4px 0 0}
.next{background:var(--soft);box-shadow:none}
.next .sec>svg.i{color:var(--accent)}
code{font:13px var(--mono);overflow-wrap:anywhere}
code.value{display:block;padding:10px;border:1px dashed var(--line);border-radius:var(--r);
word-break:break-all;white-space:pre-wrap;user-select:all}
button{margin-top:18px;padding:10px 18px;border:0;border-radius:var(--r);
background:var(--btn);color:var(--btn-ink);font:inherit;font-weight:600;cursor:pointer}
.error{color:var(--bad);background:var(--bad-soft);border-radius:var(--r);
padding:8px 12px;font-weight:600}
.steps{list-style:none;margin:0 0 22px;padding:0;display:flex;flex-wrap:wrap;gap:4px 6px}
.steps li{font-size:12.5px;padding:3px 9px;border-radius:999px;background:var(--soft);
color:var(--muted)}
.steps li.done{color:var(--ok)}
.steps li.current{background:var(--accent);color:#fff;font-weight:600}
.steps li.skipped{text-decoration:line-through}
.stepno{color:var(--muted);font-size:13px;font-weight:600;margin:0 0 4px}
progress{display:block;width:100%;height:8px;margin:10px 0;border:0;border-radius:999px;
background:var(--soft);overflow:hidden;-webkit-appearance:none;appearance:none}
progress::-webkit-progress-bar{background:var(--soft);border-radius:999px}
progress::-webkit-progress-value{background:var(--accent);border-radius:999px}
progress::-moz-progress-bar{background:var(--accent);border-radius:999px}
.meter dl{display:grid;grid-template-columns:max-content 1fr;gap:2px 14px;margin:6px 0 0;
font-size:14px}.meter dt{color:var(--muted)}.meter dd{margin:0;overflow-wrap:anywhere}
.bad{color:var(--bad)}
.details{margin:22px 0 0;font-size:13.5px;color:var(--muted)}
.details summary{cursor:pointer}
.details ul{margin:8px 0 0;padding-left:18px}.details li{margin:2px 0}
.problems li{margin:6px 0}.problems .fix{color:var(--muted);font-size:13.5px}
.actions{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
button.secondary{background:var(--soft);color:var(--ink)}
.words{display:flex;gap:8px;flex-wrap:wrap}.words input{width:9em}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
"""


def page(title: str, body: str, *, nonce: str, refresh: int | None = None) -> str:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"{meta}<title>{escape(title)} - SelfMCP installer</title>"
            f"{FAVICON_LINK}<style nonce=\"{escape(nonce)}\">{CSS}{views.CSS}{BRAND_CSS}"
            "</style></head>"
            f"<body><main>{brand_html()}{body}</main></body></html>")


def _link_or_code(value: str) -> str:
    if value.startswith("/download/"):
        v = escape(value)
        return f'<a href="{v}" download>Download</a>'
    if value.startswith(("https://", "http://127.0.0.1:", "http://localhost:", "otpauth://")):
        v = escape(value)
        return (f'<a href="{v}" target="_blank" rel="noopener noreferrer">{v}</a>')
    return f'<code class="value">{escape(value)}</code>'


def _conditions(form: Form) -> dict[str, int]:
    """``"field=value"`` -> slot k: that radio gets class ``rv<k>``, the fields shown
    only while it is picked get ``cond cd<k>`` (CSS ``:has()``, no script)."""
    out: dict[str, int] = {}
    for f in form.fields:
        if f.show_when and f.show_when not in out:
            out[f.show_when] = len(out)
    return out


def _wrap(f: FormField, inner: str, slots: Mapping[str, int]) -> str:
    if f.show_when and f.show_when in slots:
        return f'<div class="cond cd{slots[f.show_when]}">{inner}</div>'
    return f"<div>{inner}</div>"


def render_field(f: FormField, *, keep: Mapping[str, AnswerValue] | None = None,
                 slots: Mapping[str, int] | None = None) -> str:
    keep = keep or {}
    slots = slots or {}
    name = escape(f.name)
    help_ = f'<div class="help">{escape(f.help)}</div>' if f.help else ""
    label = f'<label for="f-{name}">{escape(f.label)}</label>'
    req = " required" if f.required else ""
    if f.kind == "info":
        val = f.default if isinstance(f.default, str) else ""
        return _wrap(f, f"{label}{help_}{_link_or_code(val) if val else ''}", slots)
    if f.kind == "secret":
        return _wrap(f, f"{label}{help_}<input type=\"password\" id=\"f-{name}\" "
                        f"name=\"{name}\" autocomplete=\"new-password\"{req}>", slots)
    if f.kind == "text":
        prev = keep.get(f.name, f.default)
        val = escape(prev) if isinstance(prev, str) else ""
        return _wrap(f, f"{label}{help_}<input type=\"text\" id=\"f-{name}\" "
                        f"name=\"{name}\" value=\"{val}\" maxlength=\"400\" "
                        f"autocomplete=\"off\"{req}>", slots)
    if f.kind == "confirm":
        return _wrap(f, f"<label class=\"opt\"><input type=\"checkbox\" name=\"{name}\" "
                        f"value=\"on\"{req}> <span>{escape(f.label)}</span></label>{help_}",
                     slots)
    if f.kind in ("choice", "multi_choice"):
        typ = "radio" if f.kind == "choice" else "checkbox"
        chosen = _chosen(f, keep)
        opts = []
        for c in f.choices:
            on = " checked" if c.value in chosen else ""
            off = " disabled" if c.disabled else ""
            k = slots.get(f"{f.name}={c.value}")
            rv = f' class="rv{k}"' if k is not None else ""
            hint = f' <span class="muted">{escape(c.hint)}</span>' if c.hint else ""
            opts.append(f"<label class=\"opt\"><input type=\"{typ}\" name=\"{name}\" "
                        f"value=\"{escape(c.value)}\"{rv}{on}{off}> <span>{escape(c.label)}"
                        f"{hint}</span></label>")
        return f"<fieldset><legend>{escape(f.label)}</legend>{help_}{''.join(opts)}</fieldset>"
    # retype_words
    boxes = "".join(
        f"<span><label for=\"f-{name}-{i}\">Word {p}</label><input type=\"text\" "
        f"id=\"f-{name}-{i}\" name=\"{name}.{i}\" autocomplete=\"off\" spellcheck=\"false\""
        f"{req}></span>" for i, p in enumerate(f.positions))
    return _wrap(f, f"{label}{help_}<div class=\"words\">{boxes}</div>", slots)


def _chosen(f: FormField, keep: Mapping[str, AnswerValue]) -> set[str]:
    picked = keep.get(f.name, f.default)
    return {picked} if isinstance(picked, str) else set(picked or ())  # type: ignore[arg-type]


def render_row(f: FormField, *, keep: Mapping[str, AnswerValue] | None = None) -> str:
    """A one-choice field as one compact row: name (and app in brackets, muted), a
    segmented control, the help as one muted line. A disabled option keeps its reason
    in a tooltip; the row's help line says it in words."""
    if f.kind != "choice":
        return render_field(f, keep=keep)
    name = escape(f.name)
    title, app = f.label, ""
    if f.label.endswith(")") and " (" in f.label:
        title, app = f.label[:-1].rsplit(" (", 1)
    app_html = f' <span class="app">{escape(app)}</span>' if app else ""
    why = (f'<div class="why" id="f-{name}-why">{escape(f.help)}</div>' if f.help else "")
    described = f' aria-describedby="f-{name}-why"' if f.help else ""
    chosen = _chosen(f, keep or {})
    opts = []
    for c in f.choices:
        on = " checked" if c.value in chosen else ""
        off = " disabled" if c.disabled else ""
        tip = f' title="{escape(c.hint)}"' if c.hint and c.disabled else ""
        opts.append(f"<label{tip}><input type=\"radio\" name=\"{name}\" "
                    f"value=\"{escape(c.value)}\"{on}{off}>{escape(c.label)}</label>")
    return (f"<div class=\"prow\" role=\"radiogroup\" aria-labelledby=\"f-{name}\"{described}>"
            f"<div class=\"what\"><div id=\"f-{name}\"><span class=\"name\">"
            f"{escape(title)}</span>{app_html}</div>{why}</div>"
            f"<span class=\"seg\">{''.join(opts)}</span></div>")


def render_form(form: Form, *, csrf: str, error: str | None = None,
                keep: Mapping[str, AnswerValue] | None = None) -> str:
    intro = f'<p class="help">{escape(form.intro)}</p>' if form.intro else ""
    err = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
    if any(f.view or f.group for f in form.fields):  # screen-specific views
        fields = views.render_fields(form, keep=keep, slots=_conditions(form))
    elif form.layout == "rows":
        fields = ("<div class=\"rows\">" + "".join(render_row(f, keep=keep)
                                                   for f in form.fields) + "</div>")
    else:
        slots = _conditions(form)
        fields = "".join(render_field(f, keep=keep, slots=slots) for f in form.fields)
    return (f"<h1>{escape(form.title)}</h1>{err}{intro}"
            f"<form method=\"post\" action=\"/form/{escape(form.id)}\" class=\"card\" "
            f"autocomplete=\"off\"><input type=\"hidden\" name=\"csrf\" value=\"{escape(csrf)}\">"
            f"{fields}<button type=\"submit\">{escape(form.submit)}</button></form>")


def render_log(lines: Iterable[str]) -> str:
    """Kept for other callers; the wizard pages use ``render_details``."""
    return render_details(lines, open_=True)


def render_details(lines: Iterable[str], *, open_: bool = False,
                   toggle: str | None = None) -> str:
    """What the installer did, in its own words, newest last, collapsed by default.
    ``toggle``: a page that refreshes itself would close a ``<details>`` on every refresh,
    so there a link (``/?details=1``) opens and closes the list instead."""
    items = "".join(f"<li>{escape(x)}</li>" for x in lines)
    if not items:
        return ""
    if toggle is not None:
        label = "Hide details" if open_ else "Show details"
        body = f"<ul>{items}</ul>" if open_ else ""
        return f'<div class="details"><a href="{escape(toggle)}">{label}</a>{body}</div>'
    attr = " open" if open_ else ""
    return (f'<details class="details"{attr}><summary>Details</summary><ul>{items}</ul>'
            "</details>")


_MARKS = {"done": "✓ ", "skipped": "– "}


def render_stepper(views: Iterable[Any]) -> str:
    """Every stage as a pill: done (green tick), current (blue), next (grey), skipped."""
    items = []
    for v in views:
        cur = ' aria-current="step"' if v.status == "current" else ""
        items.append(f'<li class="{escape(v.status)}"{cur}>{_MARKS.get(v.status, "")}'
                     f"{escape(v.name)}</li>")
    if not items:
        return ""
    return f'<ol class="steps" aria-label="Install steps">{"".join(items)}</ol>'


def step_heading(views: Iterable[Any]) -> str:
    """"Step 6 of 9: Upload your notes", shown over the page title."""
    vs = list(views)
    cur = next((v for v in vs if v.status == "current"), None)
    if cur is None:
        return ""
    return f'<p class="stepno">Step {cur.number} of {len(vs)}: {escape(cur.name)}</p>'


def _size(n: int) -> str:
    if n < 1024 * 1024:
        return f"{max(n, 0) / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _time_left(s: float | None) -> str:
    if s is None:
        return "working it out"
    if s < 60:
        return "less than a minute"
    m = round(s / 60)
    return f"about {m} minute{'s' if m != 1 else ''}"


def short_name(name: str, limit: int = 60) -> str:
    """A long path as its start and its file name: ``vaults/Main/…/Long note.md``."""
    if len(name) <= limit:
        return name
    head, _, tail = name.rpartition("/")
    if head and len(tail) < limit - 8:
        return f"{head[:limit - len(tail) - 2]}…/{tail}"
    half = limit // 2
    return f"{name[:half]}…{name[-half:]}"


def render_meter(m: Any) -> str:
    """A live card for one long job (``progress.Meter``): bar, counts, size, the item
    being worked on, failures so far and a rough time left."""
    pct = round(m.fraction() * 100)
    rows = [("Done", escape(f"{m.done} of {m.total} {m.unit}"))]
    if m.total_bytes:
        rows.append(("Size", escape(f"{_size(m.done_bytes)} of {_size(m.total_bytes)}")))
    if m.current:
        rows.append(("Now", f"<code>{escape(short_name(m.current))}</code>"))
    rows.append(("Time left", escape(_time_left(m.seconds_left()))))
    if m.failed:
        rows.append(("Not done", f'<span class="bad">{m.failed} (listed at the end; the '
                                 "install goes on)</span>"))
    dl = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)
    return (f'<div class="card meter"><h2>{escape(m.title)}</h2>'
            f'<progress max="100" value="{pct}" aria-label="{pct}%">{pct}%</progress>'
            f"<dl>{dl}</dl></div>")


def render_problems(problems: Iterable[Any], *, title: str = "What did not work") -> str:
    """Every recorded problem (``progress.Problem``) with what to do about it."""
    ps = list(problems)
    if not ps:
        return ""
    lis = "".join(f"<li><strong>{escape(p.item)}</strong>: {escape(p.reason)}"
                  f'<div class="fix">What to do: {_rich(p.fix)}</div></li>' for p in ps)
    return (f'<div class="card problems"><h2>{escape(title)} ({len(ps)})</h2>'
            '<p class="muted">The install did not stop for these. You can fix them later.'
            f"</p><ul>{lis}</ul></div>")


# Lucide-style line icons (24x24, stroke = currentColor), the panel's set (ADR 0099).
_ICONS = {
    "check": '<circle cx="12" cy="12" r="10"/><path d="m8 12.5 2.8 2.8L16.5 9.5"/>',
    "next": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "server": '<rect x="3" y="3" width="18" height="7" rx="2"/><rect x="3" y="14" '
              'width="18" height="7" rx="2"/><path d="M7 6.5h.01M7 17.5h.01"/>',
    "device": '<rect x="3" y="4" width="18" height="12" rx="1.5"/><path d="M2 20h20"/>',
    "backup": '<rect x="2" y="3" width="20" height="5" rx="1"/><path d="M4 8v11a2 2 0 0 0 '
              '2 2h12a2 2 0 0 0 2-2V8M10 12h4"/>',
    "undo": '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
}
_SECTION_ICONS = {"next steps": "next", "moved to your server": "server",
                  "stayed on this computer": "device", "backups": "backup",
                  "how to undo": "undo", "undo": "undo"}


def icon(name: str) -> str:
    return (f'<svg class="i" viewBox="0 0 24 24" aria-hidden="true" focusable="false">'
            f'{_ICONS.get(name, _ICONS["info"])}</svg>')


def render_summary(lines: Iterable[str]) -> str:
    """The install summary (``summary.md`` lines) as sections with an icon each; "Next
    steps" goes first in its own card."""
    sections: list[tuple[str, list[str], list[str]]] = []  # heading, items, notes
    for raw in lines:
        line = raw.rstrip()
        if line.startswith("## "):
            sections.append((line[3:], [], []))
        elif not line or line.startswith("# "):
            continue
        else:
            if not sections:
                sections.append(("", [], []))
            _, items, notes = sections[-1]
            if line.startswith("- "):
                items.append(line[2:].strip())
            else:
                notes.append(line.strip().removeprefix("(").removesuffix(")"))

    def block(head: str, items: list[str], notes: list[str]) -> str:
        lis = "".join(f"<li>{_rich(x)}</li>" for x in items)
        body = (f"<h2>{escape(head)}</h2>" if head else "") + (f"<ul>{lis}</ul>" if lis else "")
        body += "".join(f'<p class="note">{_rich(n)}</p>' for n in notes)
        return (f'<div class="sec">{icon(_SECTION_ICONS.get(head.lower(), "info"))}'
                f'<div class="body">{body}</div></div>')

    nxt = [s for s in sections if s[0].lower() == "next steps"]
    rest = [s for s in sections if s[0].lower() != "next steps"]
    out = "".join(f'<div class="card next">{block(*s)}</div>' for s in nxt)
    if rest:
        out += f'<div class="card">{"".join(block(*s) for s in rest)}</div>'
    return out


def render_done(lines: Iterable[str], finale: views.Finale | None = None) -> str:
    """The last screen: with a ``Finale`` the big ending (``views.render_finale``),
    otherwise a clear title, the summary, where it is saved."""
    if finale is not None:
        return views.render_finale(finale, list(lines))
    return (f'<h1 class="ready">{icon("check")}SelfMCP is ready</h1>'
            '<p class="muted">Also saved in <code>~/.selfmcp/summary.md</code>. You can '
            f"close this window.</p>{render_summary(lines)}")


_URL = re.compile(r"https?://[^\s<>\"'`]+")


def _rich(text: str) -> str:
    """Backticks to ``<code>``, bare http(s) URLs outside code to links."""
    parts = text.split("`")
    out = []
    for i, p in enumerate(parts):
        if i % 2:
            out.append(f"<code>{escape(p)}</code>")
            continue
        pos = 0
        for m in _URL.finditer(p):
            url = m.group(0).rstrip(".,;:)")
            out.append(escape(p[pos:m.start()]))
            u = escape(url)
            out.append(f'<a href="{u}" target="_blank" rel="noopener noreferrer">{u}</a>')
            pos = m.start() + len(url)
        out.append(escape(p[pos:]))
    return "".join(out)


def answers_from_post(form: Form, data: Mapping[str, str],
                      lists: Mapping[str, list[str]]) -> Answers:
    """Build ``Answers`` from a posted page. Unknown keys (csrf) are ignored here;
    ``validate_answers`` is what decides."""
    values: dict[str, AnswerValue] = {}
    secrets: dict[str, SecretStr] = {}
    for f in form.fields:
        if f.kind == "info":
            continue
        if f.kind == "secret":
            v = data.get(f.name, "")
            if v:
                secrets[f.name] = SecretStr(v)
        elif f.kind == "confirm":
            values[f.name] = data.get(f.name) == "on"
        elif f.kind == "multi_choice":
            values[f.name] = tuple(lists.get(f.name, []))
        elif f.kind == "retype_words":
            values[f.name] = tuple(data.get(f"{f.name}.{i}", "").strip()
                                   for i in range(len(f.positions)))
        elif f.name in data and (data[f.name] != "" or f.kind == "choice"):
            values[f.name] = data[f.name].strip() if f.kind == "text" else data[f.name]
    return Answers(form.id, values, secrets)
