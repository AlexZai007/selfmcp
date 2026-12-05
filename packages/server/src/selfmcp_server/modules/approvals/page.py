"""The approve page ``/i/<id>``: one screen, drawn by core, values escaped (ARCH §7.1).

It never asks for a password (ARCH §6.3: pages reachable from model-relayed links are
passkey only, TOTP as the typed fallback). The script is inline with a per-response CSP
nonce and talks only to this origin.
"""

from __future__ import annotations

import json
from typing import Any

from jinja2 import Environment, select_autoescape

from selfmcp_core.brand import brand_page

_STYLE = """body{font:16px/1.45 system-ui,sans-serif;max-width:34rem;margin:2rem auto;
padding:0 1rem;color:#1b1b1f;background:#fafafa}
.card{background:#fff;border:1px solid #ddd;border-radius:10px;padding:1.25rem}
h1{font-size:1.3rem;margin:.2rem 0 1rem}dl{margin:0}dt{color:#555;font-size:.85rem;
margin-top:.6rem}dd{margin:0;white-space:pre-wrap;word-break:break-word}
.warn{color:#7a4b00;font-weight:600}.err{color:#a40e26;font-weight:600}.ok{color:#0a6b2b;
font-weight:600}.row{display:flex;gap:.5rem;margin-top:1rem}
button{flex:1;padding:.7rem;font-size:1rem}input{width:100%;padding:.5rem;font-size:1rem;
box-sizing:border-box}small{color:#555}details{margin-top:1rem}
h2{font-size:1rem;margin:1.2rem 0 .2rem}.args{border-left:3px solid #ccc;padding-left:.7rem}
dd details{margin-top:.3rem}dd details div{white-space:pre-wrap;margin-top:.3rem}"""

_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="same-origin"><title>SelfMCP - approve</title>
<style>__STYLE__</style></head><body><div class="card" id="main">
<p><small>This page is drawn by your SelfMCP server. Nothing happens until you approve
with your passkey{% if 'totp' in methods %} or authenticator code{% endif %}.</small></p>
<h1>{{ p.title }}</h1>
<dl>{% for label, value in p.summary %}<dt>{{ label }}</dt><dd>{{ value }}</dd>{% endfor %}</dl>
{% if p.args or p.args_note %}<h2>Written by the assistant</h2>
<p><small>Names and values below come from the AI client, not from your server.</small></p>
<dl class="args" id="args">{% for a in p.args %}<dt>{{ a.name }}</dt><dd>{{ a.shown }}
{% if a.full %}<details><summary>Show all {{ a.size }} characters</summary>
<div>{{ a.full }}</div></details>{% endif %}</dd>{% endfor %}</dl>
{% if p.args_note %}<p><small>{{ p.args_note }}</small></p>{% endif %}{% endif %}
{% if p.warning %}<p class="warn">{{ p.warning }}</p>{% endif %}
{% if error %}<p class="err">{{ error }}</p>{% endif %}
<p id="msg" class="err" role="alert"></p>
{% if not methods %}<p class="err">No passkey or authenticator is set up on this server,
so nothing can be approved here.</p>{% endif %}
{% if 'passkey' in methods %}<div class="row">
{% if p.can_reject %}<button type="button" id="reject">Reject</button>{% endif %}
<button type="button" id="approve">{{ p.approve_label }} with passkey</button></div>
<noscript><p class="warn">Passkeys need JavaScript on this page.</p></noscript>{% endif %}
{% if 'totp' in methods %}<details{% if 'passkey' not in methods %} open{% endif %}>
<summary>Use an authenticator code instead</summary>
<form method="post" action="/i/{{ p.id }}" autocomplete="off">
<input type="hidden" name="challenge" value="{{ challenge }}">
<input type="hidden" name="csrf" value="{{ csrf }}">
<p><input name="totp" inputmode="numeric" autocomplete="one-time-code" maxlength="8"
aria-label="Authenticator code" required></p><div class="row">
{% if p.can_reject %}<button name="decision" value="reject">Reject</button>{% endif %}
<button name="decision" value="approve">{{ p.approve_label }}</button></div></form>
</details>{% endif %}
<p><small>This page expires in 5 minutes. Reload it to start again.</small></p></div>
{% if 'passkey' in methods %}<script type="application/json" id="d">{{ data }}</script>
<script nonce="{{ nonce }}">{% raw %}__SCRIPT__{% endraw %}</script>{% endif %}</body></html>"""

_RESULT = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="same-origin"><title>SelfMCP - approve</title>
<style>__STYLE__</style></head><body><div class="card">
<p class="{{ 'ok' if ok else 'err' }}" id="result">{{ message }}</p>
{% if next_path %}<p><a href="{{ next_path }}">Continue</a></p>{% endif %}
{% if retry %}<p><a href="{{ retry }}">Open the page again</a></p>{% endif %}
<p><small>You can close this page.</small></p></div></body></html>"""

# No template values are placed inside the script: data comes from the JSON block.
SCRIPT = """(function(){
var d=JSON.parse(document.getElementById('d').textContent),msg=document.getElementById('msg');
function dec(s){s=s.replace(/-/g,'+').replace(/_/g,'/');var b=atob(s),a=new Uint8Array(b.length);
for(var i=0;i<b.length;i++)a[i]=b.charCodeAt(i);return a.buffer}
function enc(b){var a=new Uint8Array(b),s='';
for(var i=0;i<a.length;i++)s+=String.fromCharCode(a[i]);
return btoa(s).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'')}
function opts(o){if(window.PublicKeyCredential&&PublicKeyCredential.parseRequestOptionsFromJSON)
return PublicKeyCredential.parseRequestOptionsFromJSON(o);var r=Object.assign({},o);
r.challenge=dec(o.challenge);r.allowCredentials=(o.allowCredentials||[]).map(function(c){
return Object.assign({},c,{id:dec(c.id)})});return r}
function json(c){if(c.toJSON)return c.toJSON();var r=c.response;return{id:c.id,rawId:enc(c.rawId),
type:c.type,response:{clientDataJSON:enc(r.clientDataJSON),authenticatorData:enc(r.authenticatorData),
signature:enc(r.signature),userHandle:r.userHandle?enc(r.userHandle):null},
clientExtensionResults:{}}}
function done(j){var m=document.getElementById('main');m.textContent='';
var p=document.createElement('p');p.id='result';p.className=j.ok?'ok':'err';
p.textContent=j.message||'Not approved.';m.appendChild(p);
if(j.next){var a=document.createElement('a');a.href=j.next;a.textContent='Continue';
m.appendChild(a)}}
function go(decision){msg.textContent='';if(!window.PublicKeyCredential){
msg.textContent='This browser has no passkey support.';return}
navigator.credentials.get({publicKey:opts(d.publicKey)}).then(function(c){
return fetch(location.pathname,{method:'POST',credentials:'same-origin',
headers:{'Content-Type':'application/json','Accept':'application/json'},
body:JSON.stringify({challenge:d.challenge,csrf:d.csrf,decision:decision,credential:json(c)})})
}).then(function(r){return r.json()}).then(done,function(){
msg.textContent='The passkey was not used. Nothing was approved.'})}
var a=document.getElementById('approve'),r=document.getElementById('reject');
if(a)a.addEventListener('click',function(){go('approve')});
if(r)r.addEventListener('click',function(){go('reject')});
})();"""

_env = Environment(autoescape=select_autoescape(default=True, default_for_string=True))
_page = _env.from_string(brand_page(
    _PAGE.replace("__STYLE__", _STYLE).replace("__SCRIPT__", SCRIPT)))
_result = _env.from_string(brand_page(_RESULT.replace("__STYLE__", _STYLE)))


def embed_json(data: Any) -> str:
    """JSON safe inside ``<script type="application/json">`` (no ``</`` or ``<!--``)."""
    return (json.dumps(data, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def approve_page(*, pending: Any, methods: tuple[str, ...], challenge: str, csrf: str,
                 public_key: Any, nonce: str, error: str | None = None) -> str:
    from markupsafe import Markup

    # embed_json escapes <, > and &: the block cannot end the script element early
    data = Markup(embed_json(  # noqa: S704
        {"challenge": challenge, "csrf": csrf, "publicKey": public_key}))
    return _page.render(p=pending, methods=methods, challenge=challenge, csrf=csrf,
                        nonce=nonce, error=error, data=data)


def result_page(*, ok: bool, message: str, next_path: str | None = None,
                retry: str | None = None) -> str:
    return _result.render(ok=ok, message=message, next_path=next_path, retry=retry)
