"""Consent / login page (server-rendered, no JS, autoescaped)."""

from __future__ import annotations

from typing import Any

from jinja2 import Environment, select_autoescape

from selfmcp_core.brand import brand_page

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect {{ client.identity if client.verified else client.name }} to SelfMCP</title>
<style>
body{font:16px/1.45 system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem;
color:#1b1b1f;background:#fafafa}
.card{background:#fff;border:1px solid #ddd;border-radius:10px;padding:1.25rem}
.who{font-size:1.25rem;font-weight:600;word-break:break-all}
.ok{color:#0a6b2b}.warn{color:#a40e26;font-weight:600}.err{color:#a40e26}
.notice{color:#7a4b00;font-weight:600}
label{display:block;margin:.75rem 0 .25rem}input,select{width:100%;padding:.5rem;
font-size:1rem;box-sizing:border-box}
.row{display:flex;gap:.5rem;margin-top:1rem}button{flex:1;padding:.6rem;font-size:1rem}
small{color:#555}label.tick{margin:.25rem 0}label.tick input{width:auto}
</style></head><body><div class="card">
<p>An application wants to connect to your SelfMCP server.</p>
<p class="who">{{ client.identity if client.kind == 'cimd' or client.verified else
client.name }}</p>
{% if official %}<p class="ok">&#10003; Verified client ({{ client.family }}) &middot;
official app</p><p><small>"Official app" means the app is genuine. Everyone uses the same
app, so it does not prove this connection is yours.</small></p>
{% elif client.verified %}<p class="ok">&#10003; Verified client ({{ client.family }})</p>
{% else %}<p class="warn">Unverified client. Its name is chosen by the app itself.</p>
{% endif %}
<p class="{{ 'notice' if official else 'warn' }}">Only continue if you started this yourself in
the last few minutes.</p>
<p><small>Identity: {{ client.identity }}<br>Name it reports{% if not client.name_verified
%} (chosen by the app, not verified){% endif %}: {{ client.name }}<br>
Returns to: {{ redirect_host }}{% if req %}<br>Request from: {{ req.ip }} (country:
{{ req.country }})<br>Browser: {{ req.user_agent }}{% endif %}<br>This page expires
{{ ttl_min }} minutes after it was opened.</small></p>
{% if error %}<p class="err">{{ error }}</p>{% endif %}
<form method="post" action="/oauth/authorize">
<input type="hidden" name="txn" value="{{ txn }}">
<label for="password">Owner password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
<label for="totp">Authenticator code</label>
<input id="totp" name="totp" inputmode="numeric" autocomplete="one-time-code" required>
<label for="preset">Access</label>
<select id="preset" name="preset">
<option value="full" {{ 'selected' if preset == 'full' }}>Full assistant (sends still
need your approval)</option>
<option value="read-only" {{ 'selected' if preset == 'read-only' }}>Read-only
(read tools and notes; no writes, no sends)</option>
<option value="custom" {{ 'selected' if preset == 'custom' }}>Custom (only what is
ticked below)</option>
</select>
{% if choices %}<details {{ 'open' if preset == 'custom' }}><summary>Custom
permissions</summary><small>Used only when Access is Custom.</small>
{% for scope, text in choices %}<label class="tick"><input type="checkbox" name="scope"
value="{{ scope }}" {{ 'checked' if scope in picked }}> {{ text }}</label>
{% endfor %}</details>{% endif %}
<label for="upstreams">Only these connectors (optional)</label>
<input id="upstreams" name="upstreams" maxlength="2000" value="{{ upstreams }}"
placeholder="all connectors" autocomplete="off">
<small>Names of connectors this connection may use, separated by spaces (for example
<code>notes mail_work</code>). Empty means all of them.</small>
<label for="mode">Tool list</label>
<select id="mode" name="mode">
<option value="compact" {{ 'selected' if mode == 'compact' }}>Compact (search on demand)</option>
<option value="full" {{ 'selected' if mode == 'full' }}>Full (tools listed directly)</option>
</select>
<label for="label">Connection name</label>
<input id="label" name="label" maxlength="80" value="{{ label }}">
{% if devices %}<p><small>Next: choose the device this connection is for.</small></p>
{% endif %}<div class="row"><button name="action" value="deny" formnovalidate>Deny</button>
<button name="action" value="approve">{{ 'Continue' if devices else 'Allow' }}</button></div>
</form></div></body></html>
"""

# Step 2 (devices enabled): shown only after the owner authenticated on step 1, so device
# names and connection labels are never visible to someone who merely opens the URL.
_PICKER = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Choose the device for {{ client.identity if client.verified else client.name }}</title>
<style>
body{font:16px/1.45 system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem;
color:#1b1b1f;background:#fafafa}
.card{background:#fff;border:1px solid #ddd;border-radius:10px;padding:1.25rem}
.warn{color:#a40e26;font-weight:600}.err{color:#a40e26}
label{display:block;margin:.75rem 0 .25rem}input,select{width:100%;padding:.5rem;
font-size:1rem;box-sizing:border-box}input[type=checkbox]{width:auto}
.row{display:flex;gap:.5rem;margin-top:1rem}button{flex:1;padding:.6rem;font-size:1rem}
small{color:#555}
</style></head><body><div class="card">
<p>Connecting <b>{{ client.identity if client.kind == 'cimd' or client.verified else
client.name }}</b> ({{ preset_label }}).{% if not client.name_verified %}<br><small>Name
it reports (chosen by the app, not verified): {{ client.name }}</small>{% endif %}</p>
{% if error %}<p class="err">{{ error }}</p>{% endif %}
{% if picker.existing %}<p class="warn">This app already has {{ picker.existing|length }}
active connection(s): {{ picker.existing|join(', ') }}. Continuing adds another one; the
existing ones stay until you revoke them.</p>{% endif %}
<form method="post" action="/oauth/authorize">
<input type="hidden" name="txn" value="{{ txn }}">
<input type="hidden" name="auth" value="{{ auth }}">
<label for="device">This connection is for device</label>
<select id="device" name="device" required>
<option value="" selected disabled>Choose a device&hellip;</option>
{% for o in picker.options %}<option value="{{ o.id }}">{{ o.name }} ({{ o.kind }}{% if
o.last_client %}; last used by {{ o.last_client }}{% endif %}{% if o.same_client %}; already
connected: {{ o.same_client|join(', ') }}{% endif %})</option>
{% endfor %}<option value="new">New device&hellip;</option>
</select>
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
<p><small>Devices only decide which instructions apply where. They never grant access.</small></p>
{% if trust_as %}<label><input type="checkbox" name="trust_as" value="{{ trust_as }}">
Trust this connection as {{ trust_name }} (only if you just started {{ trust_name }}
yourself)</label>{% endif %}
<div class="row"><button name="action" value="deny" formnovalidate>Deny</button>
<button name="action" value="approve">Allow</button></div>
</form></div></body></html>
"""

_ERROR = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Authorization error</title><style>body{font:16px system-ui;max-width:32rem;
margin:2rem auto;padding:0 1rem}</style></head><body><h1>Cannot continue</h1>
<p>{{ message }}</p></body></html>"""

_env = Environment(autoescape=select_autoescape(default=True, default_for_string=True))
_page = _env.from_string(brand_page(_PAGE))
_error = _env.from_string(brand_page(_ERROR))
_picker = _env.from_string(brand_page(_PICKER))


def consent_page(**kw: Any) -> str:
    kw.setdefault("official", False)
    kw.setdefault("devices", False)
    kw.setdefault("req", None)
    kw.setdefault("ttl_min", 10)
    kw.setdefault("choices", ())
    kw.setdefault("picked", frozenset())
    kw.setdefault("upstreams", "")
    return _page.render(**kw)


def device_picker_page(**kw: Any) -> str:
    """Step 2 of consent: device picker with no default (ADR 0020 #28)."""
    return _picker.render(**kw)


def error_page(message: str) -> str:
    return _error.render(message=message)
