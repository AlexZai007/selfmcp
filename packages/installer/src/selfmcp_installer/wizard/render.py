"""HTML for the local wizard: a ``Form`` (contract data) to a page and a posted page back
to ``Answers``. No JavaScript; one inline style block allowed by a per-response nonce."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from html import escape

from pydantic import SecretStr

from selfmcp_core.brand import BRAND_CSS, FAVICON_LINK, brand_html
from selfmcp_installer.contracts.ui import Answers, AnswerValue, Form, FormField

CSS = """
:root{--bg:#fff;--card:#fff;--soft:#f4f4f2;--ink:#1c1c1e;--muted:#6e6e73;--line:#e8e8e6;
--accent:#2563eb;--btn:#1c1c1e;--btn-ink:#fff;--bad:#c4302b;--bad-soft:#fdecea;
--r:10px;--r-lg:16px;--shadow:0 1px 2px rgba(0,0,0,.04),0 0 0 1px var(--line);
--mono:"SF Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#191919;--card:#1f1f1f;--soft:#262626;
--ink:#ededed;--muted:#9a9a9e;--line:#2c2c2c;--accent:#7aa2ff;--btn:#ededed;
--btn-ink:#151515;--bad:#ef6b66;--bad-soft:#3a1716}}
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
code{font:13px var(--mono)}
code.value{display:block;padding:10px;border:1px dashed var(--line);border-radius:var(--r);
word-break:break-all;white-space:pre-wrap;user-select:all}
button{margin-top:18px;padding:10px 18px;border:0;border-radius:var(--r);
background:var(--btn);color:var(--btn-ink);font:inherit;font-weight:600;cursor:pointer}
.error{color:var(--bad);background:var(--bad-soft);border-radius:var(--r);
padding:8px 12px;font-weight:600}
ol.log{font:12.5px/1.45 var(--mono);color:var(--muted);padding-left:22px}
ul.summary{margin:4px 0 8px;padding-left:20px}
.words{display:flex;gap:8px;flex-wrap:wrap}.words input{width:9em}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
"""


def page(title: str, body: str, *, nonce: str, refresh: int | None = None) -> str:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"{meta}<title>{escape(title)} - SelfMCP installer</title>"
            f"{FAVICON_LINK}<style nonce=\"{escape(nonce)}\">{CSS}{BRAND_CSS}</style></head>"
            f"<body><main>{brand_html()}{body}</main></body></html>")


def _link_or_code(value: str) -> str:
    if value.startswith("/download/"):
        v = escape(value)
        return f'<a href="{v}" download>Download</a>'
    if value.startswith(("https://", "http://127.0.0.1:", "http://localhost:", "otpauth://")):
        v = escape(value)
        return (f'<a href="{v}" target="_blank" rel="noopener noreferrer">{v}</a>')
    return f'<code class="value">{escape(value)}</code>'


def render_field(f: FormField, *, keep: Mapping[str, AnswerValue] | None = None) -> str:
    keep = keep or {}
    name = escape(f.name)
    help_ = f'<div class="help">{escape(f.help)}</div>' if f.help else ""
    label = f'<label for="f-{name}">{escape(f.label)}</label>'
    req = " required" if f.required else ""
    if f.kind == "info":
        val = f.default if isinstance(f.default, str) else ""
        return f"<div>{label}{help_}{_link_or_code(val) if val else ''}</div>"
    if f.kind == "secret":
        return (f"<div>{label}{help_}<input type=\"password\" id=\"f-{name}\" name=\"{name}\""
                f" autocomplete=\"new-password\"{req}></div>")
    if f.kind == "text":
        prev = keep.get(f.name, f.default)
        val = escape(prev) if isinstance(prev, str) else ""
        return (f"<div>{label}{help_}<input type=\"text\" id=\"f-{name}\" name=\"{name}\""
                f" value=\"{val}\" maxlength=\"400\" autocomplete=\"off\"{req}></div>")
    if f.kind == "confirm":
        return (f"<div><label class=\"opt\"><input type=\"checkbox\" name=\"{name}\" "
                f"value=\"on\"{req}> <span>{escape(f.label)}</span></label>{help_}</div>")
    if f.kind in ("choice", "multi_choice"):
        typ = "radio" if f.kind == "choice" else "checkbox"
        picked = keep.get(f.name, f.default)
        chosen = {picked} if isinstance(picked, str) else set(picked or ())  # type: ignore[arg-type]
        opts = []
        for c in f.choices:
            on = " checked" if c.value in chosen else ""
            off = " disabled" if c.disabled else ""
            hint = f' <span class="muted">{escape(c.hint)}</span>' if c.hint else ""
            opts.append(f"<label class=\"opt\"><input type=\"{typ}\" name=\"{name}\" "
                        f"value=\"{escape(c.value)}\"{on}{off}> <span>{escape(c.label)}"
                        f"{hint}</span></label>")
        return f"<fieldset><legend>{escape(f.label)}</legend>{help_}{''.join(opts)}</fieldset>"
    # retype_words
    boxes = "".join(
        f"<span><label for=\"f-{name}-{i}\">Word {p}</label><input type=\"text\" "
        f"id=\"f-{name}-{i}\" name=\"{name}.{i}\" autocomplete=\"off\" spellcheck=\"false\""
        f"{req}></span>" for i, p in enumerate(f.positions))
    return f"<div>{label}{help_}<div class=\"words\">{boxes}</div></div>"


def render_form(form: Form, *, csrf: str, error: str | None = None,
                keep: Mapping[str, AnswerValue] | None = None) -> str:
    intro = f'<p class="help">{escape(form.intro)}</p>' if form.intro else ""
    err = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
    fields = "".join(render_field(f, keep=keep) for f in form.fields)
    return (f"<h1>{escape(form.title)}</h1>{err}{intro}"
            f"<form method=\"post\" action=\"/form/{escape(form.id)}\" class=\"card\" "
            f"autocomplete=\"off\"><input type=\"hidden\" name=\"csrf\" value=\"{escape(csrf)}\">"
            f"{fields}<button type=\"submit\">{escape(form.submit)}</button></form>")


def render_log(lines: Iterable[str]) -> str:
    items = "".join(f"<li>{escape(x)}</li>" for x in lines)
    return f'<ol class="log">{items}</ol>' if items else ""


def render_summary(lines: Iterable[str]) -> str:
    """The install summary (Markdown-ish lines) as sections and lists."""
    out: list[str] = []
    in_list = False
    for raw in lines:
        line = raw.rstrip()
        if line.startswith("- ") or line.startswith("  ("):
            if not in_list:
                out.append("<ul class=\"summary\">")
                in_list = True
            out.append(f"<li>{_code(line[2:].strip())}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if line.startswith("## "):
            out.append(f"<h2>{escape(line[3:])}</h2>")
        elif line and not line.startswith("# "):
            out.append(f"<p>{_code(line)}</p>")
    if in_list:
        out.append("</ul>")
    return f"<div class=\"card\">{''.join(out)}</div>" if out else ""


def _code(text: str) -> str:
    parts = escape(text).split("`")
    return "".join(f"<code>{p}</code>" if i % 2 else p for i, p in enumerate(parts))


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
