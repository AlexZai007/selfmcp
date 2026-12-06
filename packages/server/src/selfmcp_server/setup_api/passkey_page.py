"""``/setup/passkey/<token>``: the page where the owner adds a passkey during the install
(ADR 0108). The installer shows the link (``POST /setup/api/passkey-link``); the page runs
the WebAuthn registration on the server's own origin and posts the new credential back as
JSON with the vault password, which vaultd needs to pin a passkey.
"""

from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from jinja2 import Environment, select_autoescape
from markupsafe import Markup

from selfmcp_server.auth.guard import origin_of
from selfmcp_server.auth.page_style import WEBAUTHN_JS, head, top
from selfmcp_server.setup_api.routes import _body, _ip
from selfmcp_server.setup_api.service import PasskeyRetry, SetupError, SetupService

_PAGE = """<!doctype html><html lang="en"><head>__HEAD__</head><body><main class="wrap">
__TOP__<div class="card" id="main">
{% if device == 'phone' %}<h1>Add a passkey on your phone</h1>
<p class="lead">Your phone then signs you in to SelfMCP and approves actions with Face ID or
your fingerprint. In the next step choose <b>&ldquo;Use a phone or tablet&rdquo;</b> and scan
the QR code with your phone&rsquo;s camera.</p>
{% else %}<h1>Add a passkey on this computer</h1>
<p class="lead">This computer then signs you in to SelfMCP and approves actions with Touch
ID, Face ID or Windows Hello instead of a code.</p>{% endif %}
<p class="note err hidden" id="msg" role="alert"></p>
<form id="f" autocomplete="off">
<label for="password">{{ 'Vault password' if advanced else 'Owner password' }}</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
<p class="small">Your server checks it once to add this passkey to your vault.</p>
<label for="label">Passkey name</label>
<input id="label" name="label" maxlength="60" value="{{ label }}">
<div class="actions"><button class="btn primary" id="go" type="submit">Add passkey</button>
</div></form>
<noscript><p class="note warn">Adding a passkey needs JavaScript on this page.</p></noscript>
</div>
<p class="foot">This link works for 30 minutes and only for you. Nothing here is shared
with the installer.</p></main>
<script type="application/json" id="d">{{ data }}</script>
<script nonce="{{ nonce }}">__SCRIPT__</script></body></html>"""

_SCRIPT = WEBAUTHN_JS + r"""
(function(){var d=JSON.parse(document.getElementById('d').textContent),
f=document.getElementById('f'),b=document.getElementById('go'),m=document.getElementById('msg'),
pending=null;
function say(t){m.textContent=t;m.classList.remove('hidden');b.disabled=false;
b.textContent=pending?'Try again':'Add passkey'}
function done(j){var c=document.getElementById('main');c.textContent='';
var h=document.createElement('h1');h.textContent='Passkey added';c.appendChild(h);
var p=document.createElement('p');p.className='note ok';p.setAttribute('role','status');
p.textContent='“'+j.label+'” is ready. Go back to the installer and press Continue.';
c.appendChild(p);var s=document.createElement('p');s.className='small';
s.textContent='You can close this tab.';c.appendChild(s)}
function send(body){b.textContent='Saving…';body.password=f.elements.password.value;
body.label=f.elements.label.value;
fetch(location.pathname,{method:'POST',credentials:'same-origin',
headers:{'Content-Type':'application/json','Accept':'application/json'},
body:JSON.stringify(body)}).then(function(r){return r.json().then(function(j){
if(r.ok&&j.ok){done(j);return}pending=j.pending||null;
var e=j.error||'your server did not save the passkey';
say(e.charAt(0).toUpperCase()+e.slice(1)+'.')})}).catch(function(){
say('Your server did not answer. Check your connection and try again.')})}
f.addEventListener('submit',function(ev){ev.preventDefault();m.classList.add('hidden');
b.disabled=true;if(pending){send({pending:pending});return}
if(!window.PublicKeyCredential||!navigator.credentials||!navigator.credentials.create){
say('This browser cannot create passkeys. Try Safari, Chrome or Edge, '+
'or continue without a passkey in the installer.');return}
b.textContent='Waiting for your passkey…';
navigator.credentials.create({publicKey:createOpts(d.options)}).then(function(c){
send({credential:attestationJSON(c),state:d.state})},function(e){
say(e&&e.name==='InvalidStateError'?
'This device already has a passkey for your server. Go back to the installer and press Continue.':
'The passkey was not created (cancelled or timed out). Press the button to try again.')})});
})();"""

_ERROR = """<!doctype html><html lang="en"><head>__HEAD__</head><body><main class="wrap">
__TOP__<div class="card"><h1>This link does not work</h1>
<p class="note err">{{ message[:1]|upper }}{{ message[1:] }}.</p>
<p class="small">You can also continue without a passkey in the installer and add one later
in your panel: Advanced &rarr; Security.</p></div></main></body></html>"""

_env = Environment(autoescape=select_autoescape(default=True, default_for_string=True))


def _fill(doc: str, title: str) -> str:
    return (doc.replace("__HEAD__", head(title)).replace("__TOP__", top("{{ host }}"))
            .replace("__SCRIPT__", "{% raw %}" + _SCRIPT + "{% endraw %}"))


_page = _env.from_string(_fill(_PAGE, "Add a passkey - SelfMCP"))
_error = _env.from_string(_fill(_ERROR, "Passkey link - SelfMCP"))


def _headers(nonce: str | None) -> dict[str, str]:
    script = f"script-src 'nonce-{nonce}'; connect-src 'self'; " if nonce else ""
    return {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                f"{script}frame-ancestors 'none'; base-uri 'none'; form-action 'none'")}


def build_page_router(svc: SetupService) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    def host() -> str:
        pk = svc.deps.refresh().passkeys
        return urlsplit(pk.origin).netloc if pk is not None else ""

    @router.get("/setup/passkey/{token}")
    async def page(request: Request) -> Response:
        from selfmcp_server.modules.approvals.page import embed_json

        try:
            got = await svc.passkey_page(request.path_params["token"])
        except SetupError as e:
            return HTMLResponse(_error.render(message=str(e), host=host()),
                                status_code=e.status, headers=_headers(None))
        nonce = secrets.token_urlsafe(16)
        data = Markup(embed_json({"options": got["options"],  # noqa: S704 - escaped
                                  "state": got["state"]}))
        return HTMLResponse(_page.render(device=got["device"], advanced=got["advanced"],
                                         label=got["label"], data=data, nonce=nonce,
                                         host=host()),
                            headers=_headers(nonce))

    @router.post("/setup/passkey/{token}")
    async def register(request: Request) -> Response:
        no_store = {"Cache-Control": "no-store"}
        pk = svc.deps.refresh().passkeys
        origin = request.headers.get("origin", "")
        site = request.headers.get("sec-fetch-site")
        if pk is None or not origin or origin_of(origin) != pk.origin or \
                site not in (None, "same-origin"):
            return JSONResponse({"error": "request from another site refused"},
                                status_code=403, headers=no_store)
        try:
            b = await _body(request)
            out = await svc.passkey_register(
                request.path_params["token"], b.get("credential"), b.get("state"),
                b.get("password"), b.get("label"), _ip(request), b.get("pending"))
        except PasskeyRetry as e:
            return JSONResponse({"error": str(e), "pending": e.pending},
                                status_code=e.status, headers=no_store)
        except SetupError as e:
            return JSONResponse({"error": str(e)}, status_code=e.status, headers=no_store)
        return JSONResponse(out, headers=no_store)

    return router

