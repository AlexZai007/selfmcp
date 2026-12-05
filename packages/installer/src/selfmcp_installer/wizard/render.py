"""HTML for the local wizard: a ``Form`` (contract data) to a page and a posted page back
to ``Answers``. No JavaScript; one inline style block allowed by a per-response nonce."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from html import escape

from pydantic import SecretStr

from selfmcp_core.brand import BRAND_CSS, FAVICON_LINK, brand_html
from selfmcp_installer.contracts.ui import Answers, AnswerValue, Form, FormField

CSS = """
:root{--fg:#1d1d1f;--muted:#5f6368;--bg:#fff;--card:#f6f7f9;--line:#d9dce1;--accent:#2b59c3;
--bad:#b3261e}
@media (prefers-color-scheme:dark){:root{--fg:#ececf1;--muted:#a3a7ae;--bg:#16171a;
--card:#1f2125;--line:#33363c;--accent:#7aa2ff;--bad:#ff8a80}}
body{font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--fg);
background:var(--bg);margin:0;padding:24px 16px}
main{max-width:640px;margin:0 auto}h1{font-size:1.4rem;margin:0 0 8px}
.muted{color:var(--muted)}.card{background:var(--card);border:1px solid var(--line);
border-radius:10px;padding:16px;margin:16px 0}
label{display:block;font-weight:600;margin-top:12px}.help{color:var(--muted);
font-size:.92rem;margin:2px 0 6px;white-space:pre-line}
input[type=text],input[type=password]{width:100%;box-sizing:border-box;padding:8px;
border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg)}
.opt{font-weight:400;display:flex;gap:8px;align-items:flex-start;margin:6px 0}
code.value{display:block;padding:10px;border:1px dashed var(--line);border-radius:6px;
word-break:break-all;white-space:pre-wrap;user-select:all}
button{margin-top:16px;padding:10px 18px;border:0;border-radius:6px;background:var(--accent);
color:#fff;font-weight:600;cursor:pointer}.error{color:var(--bad);font-weight:600}
ol.log{font:13px/1.4 ui-monospace,Menlo,Consolas,monospace;color:var(--muted);padding-left:20px}
.words{display:flex;gap:8px;flex-wrap:wrap}.words input{width:9em}
a{color:var(--accent)}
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
