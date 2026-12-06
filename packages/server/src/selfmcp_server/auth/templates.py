"""The MCP sign-in pages: consent, device picker, error (server-rendered, autoescaped).

The consent page works without JavaScript (password + authenticator code). When the owner
has a passkey, one small nonce'd script runs the passkey ceremony and posts the same form
(ADR 0108). Look: ``page_style``.
"""

from __future__ import annotations

from typing import Any

from jinja2 import Environment, select_autoescape
from markupsafe import Markup

from selfmcp_server.auth.page_style import WEBAUTHN_JS, head, top

# Who is asking, as the heading says it. Only a name the server can vouch for is shown as
# the app's name (a CIMD document on a trusted host); a self-registered client is named
# by what was verified about it (its return address) or shown as "calls itself".
_WHO = """{%- if client.name_verified -%}{{ client.name }}
{%- elif client.kind == 'cimd' or client.verified -%}{{ client.identity }}
{%- else -%}{{ client.name }}{%- endif -%}"""

_PAGE = """<!doctype html>
<html lang="en"><head>__HEAD__</head><body><main class="wrap">__TOP__
<div class="card">
{% set who %}__WHO__{% endset %}
<div class="app"><div class="app-icon" aria-hidden="true">{{ (who|trim)[:1]|upper }}</div>
<div><h1><span class="who">{% if not client.verified %}An app that calls itself
&ldquo;{{ who|trim }}&rdquo;{% else %}{{ who|trim }}{% endif %}</span> wants to connect to your
SelfMCP</h1>
{% if official %}<span class="badge ok">&#10003; Verified app &middot; official app</span>
{% elif client.verified %}<span class="badge ok">&#10003; Verified app</span>
{% else %}<span class="badge warn">Unverified app</span>{% endif %}</div></div>
{% if error %}<p class="note err" role="alert">{{ error }}</p>{% endif %}
{% if official %}<p class="small">&ldquo;Official app&rdquo; means the app is genuine.
Everyone uses the same app, so it does not prove this connection is yours.</p>
{% elif not client.verified %}<p class="note warn">This app chose its own name; SelfMCP
could not check it.</p>{% endif %}
<p class="note {{ 'info' if official else 'warn' }}">Only continue if you started this
yourself in the last few minutes.</p>
<form method="post" action="/oauth/authorize" id="consent">
<input type="hidden" name="txn" value="{{ txn }}">
<h2>What it can do</h2>
<div class="choices" role="radiogroup" aria-label="Access">
<label class="choice"><input type="radio" name="preset" value="full"
{{ 'checked' if preset == 'full' }}><span><b>Full assistant</b><span>Use your notes,
skills, profile and connected MCPs. Sending messages and showing vault values follow your
Permissions settings.</span></span></label>
<label class="choice"><input type="radio" name="preset" value="read-only"
{{ 'checked' if preset == 'read-only' }}><span><b>Read-only</b><span>Read your notes and
call tools that only read. It cannot change, send or delete anything.</span></span></label>
<label class="choice"><input type="radio" name="preset" value="custom"
{{ 'checked' if preset == 'custom' }}><span><b>Custom</b><span>Only the permissions you tick
under &ldquo;More options&rdquo;.</span></span></label>
</div>
<h2>Confirm it&rsquo;s you</h2>
{% if passkey %}<p class="small" id="pk-help">Use the passkey on this device (Touch ID,
Face ID, Windows Hello) or your phone.</p>
<p class="note err hidden" id="pk-msg" role="alert"></p>
<div class="actions"><button type="button" class="btn primary" id="pk">
Approve with passkey</button>
<button class="btn secondary" name="action" value="deny" formnovalidate>Cancel</button></div>
<noscript><p class="note warn">Passkeys need JavaScript. Use your password and code
below.</p></noscript>
<details id="pw"{{ ' open' if error_pw }}><summary>Use password and authenticator code
instead</summary>{% endif %}
<label for="password">Owner password</label>
<input id="password" name="password" type="password" autocomplete="current-password"
required>
<label for="totp">Authenticator code</label>
<input id="totp" name="totp" class="code" inputmode="numeric" pattern="[0-9 ]*"
maxlength="8" autocomplete="one-time-code" placeholder="123456" required>
<p class="small">The 6-digit code from your authenticator app. A code works once.</p>
<div class="actions{{ '' if passkey else ' two' }}">{% if not passkey %}<button
class="btn secondary" name="action" value="deny" formnovalidate>Cancel</button>{% endif %}
<button class="btn primary" name="action" value="approve">{{ 'Continue' if devices else
'Approve' }}</button></div>
{% if passkey %}</details>{% endif %}
<details{{ ' open' if preset == 'custom' and error }}><summary>More options</summary>
{% if choices %}<p class="small">Custom permissions (used only when Custom is picked):</p>
{% for scope, text in choices %}<label class="tick"><input type="checkbox" name="scope"
value="{{ scope }}" {{ 'checked' if scope in picked }}> {{ text }}</label>
{% endfor %}{% endif %}
<label for="upstreams">Only these connectors</label>
<input id="upstreams" name="upstreams" maxlength="2000" value="{{ upstreams }}"
placeholder="all connectors" autocomplete="off">
<p class="small">Names separated by spaces, for example <code>notes mail_work</code>.
Empty means all of them.</p>
<label for="mode">Tool list</label>
<select id="mode" name="mode">
<option value="compact" {{ 'selected' if mode == 'compact' }}>Compact (search on demand)</option>
<option value="full" {{ 'selected' if mode == 'full' }}>Full (tools listed directly)</option>
</select>
<label for="label">Connection name</label>
<input id="label" name="label" maxlength="80" value="{{ label }}">
</details>
<details><summary>Request details</summary>
<dl class="facts"><dt>Identity</dt><dd>{{ client.identity }}</dd>
<dt>Name it reports</dt><dd>{{ client.name }}{% if not client.name_verified
%} (chosen by the app, not verified){% endif %}</dd>
<dt>Returns to</dt><dd>{{ redirect_host }}</dd>
{% if req %}<dt>Request from</dt><dd>{{ req.ip }} (country: {{ req.country }})</dd>
<dt>Browser</dt><dd>{{ req.user_agent }}</dd>{% endif %}</dl>
</details>
{% if devices %}<p class="small">Next: choose the device this connection is for.</p>
{% endif %}</form></div>
<p class="foot">This page expires {{ ttl_min }} minutes after it was opened.</p>
</main>
{% if passkey %}<script type="application/json" id="pkd">{{ passkey.data }}</script>
<script nonce="{{ passkey.nonce }}">__SCRIPT__</script>{% endif %}
</body></html>
"""

_SCRIPT = WEBAUTHN_JS + r"""
(function(){var d=JSON.parse(document.getElementById('pkd').textContent),
f=document.getElementById('consent'),b=document.getElementById('pk'),
m=document.getElementById('pk-msg');
function say(t){m.textContent=t;m.classList.remove('hidden');b.disabled=false;
document.getElementById('pw').open=true}
b.addEventListener('click',function(){m.classList.add('hidden');
if(!window.PublicKeyCredential||!navigator.credentials){
say('This browser cannot use passkeys. Use your password and code instead.');return}
b.disabled=true;navigator.credentials.get({publicKey:getOpts(d.publicKey)}).then(function(c){
function put(n,v){var i=document.createElement('input');i.type='hidden';i.name=n;i.value=v;
f.appendChild(i)}
put('pk_credential',JSON.stringify(assertionJSON(c)));put('pk_state',d.state);
put('action','approve');f.submit()}).catch(function(){
say('The passkey was not used. Try again, or use your password and code.')})});
})();"""

# Step 2 (devices enabled): shown only after the owner authenticated on step 1, so device
# names and connection labels are never visible to someone who merely opens the URL.
_PICKER = """<!doctype html>
<html lang="en"><head>__HEAD__</head><body><main class="wrap">__TOP__
<div class="card">
<h1>Which device is this for?</h1>
<p class="lead">Connecting <b>{{ client.identity if client.kind == 'cimd' or client.verified
else client.name }}</b> ({{ preset_label }}).{% if not client.name_verified %}<br><small>Name
it reports (chosen by the app, not verified): {{ client.name }}</small>{% endif %}</p>
{% if error %}<p class="note err" role="alert">{{ error }}</p>{% endif %}
{% if picker.existing %}<p class="note warn">This app already has {{ picker.existing|length }}
active connection(s): {{ picker.existing|join(', ') }}. Continuing adds another one; the
existing ones stay until you revoke them.</p>{% endif %}
<form method="post" action="/oauth/authorize">
<input type="hidden" name="txn" value="{{ txn }}">
<input type="hidden" name="auth" value="{{ auth }}">
<label for="device">Device</label>
<select id="device" name="device" required>
<option value="" selected disabled>Choose a device&hellip;</option>
{% for o in picker.options %}<option value="{{ o.id }}">{{ o.name }} ({{ o.kind }}{% if
o.last_client %}; last used by {{ o.last_client }}{% endif %}{% if o.same_client %}; already
connected: {{ o.same_client|join(', ') }}{% endif %})</option>
{% endfor %}<option value="new">New device&hellip;</option>
</select>
<h2>Or add a new device</h2>
<label for="device_name">New device name</label>
<input id="device_name" name="device_name" maxlength="40"
value="{{ account_name if picker.suggest_account else '' }}">
<label for="device_kind">New device kind</label>
<select id="device_kind" name="device_kind">
<option value="computer">Computer</option>
<option value="account_surface" {{ 'selected' if picker.suggest_account }}>Account (claude.ai
web, Desktop and mobile)</option>
<option value="cloud_session">Cloud session</option>
</select>
<p class="small">Devices only decide which instructions apply where. They never grant
access.</p>
{% if trust_as %}<label class="tick"><input type="checkbox"
name="trust_as" value="{{ trust_as }}"> Trust this connection as {{ trust_name }} (only if
you just started
{{ trust_name }} yourself)</label>{% endif %}
<div class="actions two"><button class="btn secondary" name="action" value="deny"
formnovalidate>Cancel</button>
<button class="btn primary" name="action" value="approve">Approve</button></div>
</form></div></main></body></html>
"""

_ERROR = """<!doctype html><html lang="en"><head>__HEAD__</head><body><main class="wrap">
__TOP__<div class="card"><h1>Cannot continue</h1><p class="note err">{{ message }}</p>
<p class="small">Close this tab and start the connection again from your AI app.</p>
</div></main></body></html>"""


def _fill(doc: str, title: str) -> str:
    return (doc.replace("__HEAD__", head(title)).replace("__TOP__", top())
            .replace("__WHO__", _WHO).replace("__SCRIPT__", "{% raw %}" + _SCRIPT
                                              + "{% endraw %}"))


_env = Environment(autoescape=select_autoescape(default=True, default_for_string=True))
_page = _env.from_string(_fill(_PAGE, "Connect {% set w %}" + _WHO
                               + "{% endset %}{{ w|trim }} to SelfMCP"))
_error = _env.from_string(_fill(_ERROR, "Cannot continue - SelfMCP"))
_picker = _env.from_string(_fill(_PICKER, "Choose the device for {{ client.identity if "
                                 "client.verified else client.name }}"))


def consent_page(**kw: Any) -> str:
    """``passkey``: ``{"data": <embedded JSON {publicKey, state}>, "nonce": ...}`` or None."""
    kw.setdefault("official", False)
    kw.setdefault("devices", False)
    kw.setdefault("req", None)
    kw.setdefault("ttl_min", 10)
    kw.setdefault("choices", ())
    kw.setdefault("picked", frozenset())
    kw.setdefault("upstreams", "")
    kw.setdefault("passkey", None)
    kw.setdefault("error_pw", False)
    if kw["passkey"] is not None:
        kw["passkey"] = {**kw["passkey"], "data": Markup(kw["passkey"]["data"])}  # noqa: S704
    return _page.render(**kw)


def device_picker_page(**kw: Any) -> str:
    """Step 2 of consent: device picker with no default (ADR 0020 #28)."""
    return _picker.render(**kw)


def error_page(message: str) -> str:
    return _error.render(message=message)
