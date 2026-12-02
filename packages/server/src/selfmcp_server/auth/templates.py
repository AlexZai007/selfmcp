"""Consent / login page (server-rendered, no JS, autoescaped)."""

from __future__ import annotations

from typing import Any

from jinja2 import Environment, select_autoescape

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect {{ client.name }} to SelfMCP</title>
<style>
body{font:16px/1.45 system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem;
color:#1b1b1f;background:#fafafa}
.card{background:#fff;border:1px solid #ddd;border-radius:10px;padding:1.25rem}
.who{font-size:1.25rem;font-weight:600;word-break:break-all}
.ok{color:#0a6b2b}.warn{color:#a40e26;font-weight:600}.err{color:#a40e26}
label{display:block;margin:.75rem 0 .25rem}input,select{width:100%;padding:.5rem;
font-size:1rem;box-sizing:border-box}
.row{display:flex;gap:.5rem;margin-top:1rem}button{flex:1;padding:.6rem;font-size:1rem}
small{color:#555}
</style></head><body><div class="card">
<p>An application wants to connect to your SelfMCP server.</p>
<p class="who">{{ client.identity if client.kind == 'cimd' else client.name }}</p>
{% if client.verified %}<p class="ok">&#10003; Verified client ({{ client.family }})</p>
{% else %}<p class="warn">Unverified client. Only continue if you started this connection
yourself just now.</p>{% endif %}
<p><small>Identity: {{ client.identity }}<br>Name it reports: {{ client.name }}<br>
Returns to: {{ redirect_host }}</small></p>
{% if error %}<p class="err">{{ error }}</p>{% endif %}
<form method="post" action="/oauth/authorize">
<input type="hidden" name="txn" value="{{ txn }}">
<label for="password">Owner password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
<label for="totp">Authenticator code</label>
<input id="totp" name="totp" inputmode="numeric" autocomplete="one-time-code" required>
<label for="preset">Access</label>
<select id="preset" name="preset">
<option value="full" {{ 'selected' if preset == 'full' }}>My device: full assistant</option>
<option value="read-only" {{ 'selected' if preset == 'read-only' }}>Read-only
(read tools and notes; no writes, no sends)</option>
</select>
<label for="mode">Tool list</label>
<select id="mode" name="mode">
<option value="compact" {{ 'selected' if mode == 'compact' }}>Compact (search on demand)</option>
<option value="full" {{ 'selected' if mode == 'full' }}>Full (tools listed directly)</option>
</select>
<label for="label">Connection name</label>
<input id="label" name="label" maxlength="80" value="{{ label }}">
<div class="row"><button name="action" value="deny" formnovalidate>Deny</button>
<button name="action" value="approve">Allow</button></div>
</form></div></body></html>
"""

_ERROR = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Authorization error</title></head><body style="font:16px system-ui;max-width:32rem;
margin:2rem auto"><h1>Cannot continue</h1><p>{{ message }}</p></body></html>"""

_env = Environment(autoescape=select_autoescape(default=True, default_for_string=True))
_page = _env.from_string(_PAGE)
_error = _env.from_string(_ERROR)


def consent_page(**kw: Any) -> str:
    return _page.render(**kw)


def error_page(message: str) -> str:
    return _error.render(message=message)
