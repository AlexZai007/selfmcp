"""Look of the server's stand-alone sign-in pages: the MCP sign-in (OAuth consent) and the
installer's passkey page (ADR 0108).

One inline stylesheet (the pages run under ``default-src 'none'``): white or near-black,
one blue (``brand.ACCENT``), the system font, light and dark from the browser setting,
one column that fits a phone. ``WEBAUTHN_JS`` holds the browser-side helpers both pages
share (base64url and the JSON forms py_webauthn reads).
"""

from __future__ import annotations

from selfmcp_core.brand import ACCENT, FAVICON_LINK, brand_html

PAGE_CSS = """
:root{color-scheme:light dark;--bg:#f5f5f7;--card:#fff;--ink:#111113;--muted:#5f6168;
--line:#e4e4e7;--soft:#f4f4f5;--accent:__ACCENT__;--accent-ink:#fff;--accent-soft:#eef3fe;
--ok:#067647;--ok-soft:#ecfdf3;--warn:#93370d;--warn-soft:#fffaeb;--bad:#b42318;
--bad-soft:#fef3f2;--focus:rgba(37,99,235,.35)}
@media (prefers-color-scheme:dark){:root{--bg:#0b0b0c;--card:#161618;--ink:#f4f4f5;
--muted:#a1a1aa;--line:#2b2b30;--soft:#1f1f23;--accent-soft:#16233f;--ok:#4ade80;
--ok-soft:#10261a;--warn:#fbbf24;--warn-soft:#2a2010;--bad:#f87171;--bad-soft:#2c1414;
--focus:rgba(122,162,255,.45)}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;min-height:100vh;background:var(--bg);color:var(--ink);
font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,Roboto,sans-serif;
display:flex;flex-direction:column;align-items:center;padding:32px 16px 48px}
.wrap{width:100%;max-width:440px}
.top{display:flex;align-items:center;justify-content:space-between;margin:0 0 16px}
.brand{display:flex;align-items:center;gap:8px;font-weight:650;font-size:17px;margin:0}
.brand svg{flex:none}
.host{font-size:13px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;
white-space:nowrap;max-width:55%}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;
padding:24px;box-shadow:0 1px 2px rgba(0,0,0,.04),0 8px 24px rgba(0,0,0,.04)}
h1{font-size:21px;line-height:1.3;margin:0 0 8px;font-weight:650;letter-spacing:-.01em;
overflow-wrap:anywhere}
h2{font-size:13px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;
color:var(--muted);margin:24px 0 8px}
p{margin:0 0 12px}
.lead{color:var(--muted);margin:0 0 16px}
.app{display:flex;align-items:center;gap:12px;margin:0 0 16px}
.app-icon{width:44px;height:44px;border-radius:12px;background:var(--accent-soft);
color:var(--accent);display:flex;align-items:center;justify-content:center;
font-weight:700;font-size:19px;flex:none}
.badge{display:inline-flex;align-items:center;gap:4px;font-size:13px;font-weight:600;
padding:2px 8px;border-radius:999px;margin-top:2px}
.badge.ok{color:var(--ok);background:var(--ok-soft)}
.badge.warn{color:var(--warn);background:var(--warn-soft)}
.note{font-size:14px;border-radius:10px;padding:10px 12px;margin:0 0 16px}
.note.warn{background:var(--warn-soft);color:var(--warn)}
.note.err{background:var(--bad-soft);color:var(--bad);font-weight:500}
.note.ok{background:var(--ok-soft);color:var(--ok);font-weight:500}
.note.info{background:var(--soft);color:var(--muted)}
.small,small{font-size:13px;color:var(--muted)}
ul.can{list-style:none;padding:0;margin:0 0 4px}
ul.can li{position:relative;padding:3px 0 3px 26px;font-size:15px}
ul.can li:before{content:"";position:absolute;left:4px;top:10px;width:12px;height:7px;
border-left:2px solid var(--accent);border-bottom:2px solid var(--accent);
transform:rotate(-45deg)}
ul.can li.no:before{width:12px;height:0;top:14px;border-left:0;border-bottom:2px solid
var(--muted);transform:none}
ul.can li.no{color:var(--muted)}
.choices{display:grid;gap:8px}
.choice{display:flex;gap:10px;align-items:flex-start;border:1px solid var(--line);font-weight:400;
border-radius:12px;padding:12px;cursor:pointer;margin:0}
.choice:has(input:checked){border-color:var(--accent);background:var(--accent-soft)}
.choice input{margin:3px 0 0;accent-color:var(--accent);width:18px;height:18px;flex:none}
.choice b{display:block;font-weight:600;color:var(--ink);font-size:15px}
.choice span{display:block;font-size:14px;color:var(--muted);font-weight:400}
label{display:block;font-size:14px;font-weight:600;margin:14px 0 6px}
input[type=password],input[type=text],input:not([type]),input[type=search],select{
width:100%;font:inherit;color:var(--ink);background:var(--card);border:1px solid var(--line);
border-radius:10px;padding:11px 12px;min-height:46px}
input:focus,select:focus,button:focus-visible,summary:focus-visible,a:focus-visible{
outline:none;box-shadow:0 0 0 3px var(--focus);border-color:var(--accent)}
input.code{letter-spacing:.2em;font-variant-numeric:tabular-nums}
.tick{display:flex;gap:8px;align-items:flex-start;font-weight:400;font-size:14px;
margin:6px 0}
.tick input{width:auto;min-height:0;margin-top:3px;accent-color:var(--accent)}
.btn{display:flex;align-items:center;justify-content:center;gap:8px;width:100%;font:inherit;
font-weight:600;font-size:16px;border-radius:12px;padding:12px 16px;min-height:48px;
border:1px solid transparent;cursor:pointer;text-decoration:none}
.btn.primary{background:var(--accent);color:var(--accent-ink)}
.btn.primary:hover{filter:brightness(1.08)}
.btn.secondary{background:transparent;color:var(--ink);border-color:var(--line)}
.btn.secondary:hover{background:var(--soft)}
.btn[disabled]{opacity:.6;cursor:default}
.actions{display:grid;gap:10px;margin-top:20px}
.actions.two{grid-template-columns:1fr 1fr}
.or{display:flex;align-items:center;gap:12px;color:var(--muted);font-size:13px;
margin:18px 0 4px}
.or:before,.or:after{content:"";flex:1;border-top:1px solid var(--line)}
details{border-top:1px solid var(--line);margin-top:20px;padding-top:4px}
details>summary{cursor:pointer;list-style:none;padding:10px 0;font-size:15px;
font-weight:600;color:var(--ink);display:flex;justify-content:space-between}
details>summary::-webkit-details-marker{display:none}
details>summary:after{content:"+";color:var(--muted);font-weight:400}
details[open]>summary:after{content:"\\2212"}
dl.facts{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;font-size:13px;margin:4px 0 8px}
dl.facts dt{color:var(--muted)}dl.facts dd{margin:0;overflow-wrap:anywhere}
code{font:13px ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--soft);
padding:1px 5px;border-radius:5px}
a{color:var(--accent)}
.foot{font-size:12px;color:var(--muted);text-align:center;margin-top:16px}
.hidden{display:none}
@media (max-width:420px){body{padding:16px 12px 32px}.card{padding:20px 16px}
h1{font-size:19px}.actions.two{display:flex;flex-direction:column-reverse}}
""".replace("__ACCENT__", ACCENT)

# Browser helpers shared by the pages that run a WebAuthn ceremony. ES5 on purpose.
WEBAUTHN_JS = r"""
function b64d(s){s=s.replace(/-/g,'+').replace(/_/g,'/');while(s.length%4)s+='=';
var b=atob(s),a=new Uint8Array(b.length);for(var i=0;i<b.length;i++)a[i]=b.charCodeAt(i);
return a.buffer}
function b64e(buf){var a=new Uint8Array(buf),s='';for(var i=0;i<a.length;i++)
s+=String.fromCharCode(a[i]);return btoa(s).replace(/\+/g,'-').replace(/\//g,'_')
.replace(/=+$/,'')}
function getOpts(o){if(window.PublicKeyCredential&&PublicKeyCredential.parseRequestOptionsFromJSON)
return PublicKeyCredential.parseRequestOptionsFromJSON(o);var r=Object.assign({},o);
r.challenge=b64d(o.challenge);r.allowCredentials=(o.allowCredentials||[]).map(function(c){
return Object.assign({},c,{id:b64d(c.id)})});return r}
function createOpts(o){if(window.PublicKeyCredential&&
PublicKeyCredential.parseCreationOptionsFromJSON)
return PublicKeyCredential.parseCreationOptionsFromJSON(o);var r=Object.assign({},o);
r.challenge=b64d(o.challenge);r.user=Object.assign({},o.user,{id:b64d(o.user.id)});
r.excludeCredentials=(o.excludeCredentials||[]).map(function(c){
return Object.assign({},c,{id:b64d(c.id)})});return r}
function assertionJSON(c){if(c.toJSON)return c.toJSON();var r=c.response;return{id:c.id,
rawId:b64e(c.rawId),type:c.type,response:{clientDataJSON:b64e(r.clientDataJSON),
authenticatorData:b64e(r.authenticatorData),signature:b64e(r.signature),
userHandle:r.userHandle?b64e(r.userHandle):null},clientExtensionResults:{}}}
function attestationJSON(c){if(c.toJSON)return c.toJSON();var r=c.response;return{id:c.id,
rawId:b64e(c.rawId),type:c.type,response:{clientDataJSON:b64e(r.clientDataJSON),
attestationObject:b64e(r.attestationObject),transports:r.getTransports?r.getTransports():[]},
clientExtensionResults:c.getClientExtensionResults?c.getClientExtensionResults():{}}}
"""


def head(title: str) -> str:
    """``<head>`` contents: charset, viewport, title placeholder already escaped by the
    caller (Jinja), favicon and the stylesheet."""
    return ('<meta charset="utf-8"><meta name="viewport" content="width=device-width, '
            'initial-scale=1"><meta name="color-scheme" content="light dark">'
            f'<meta name="referrer" content="same-origin"><title>{title}</title>'
            f'{FAVICON_LINK}<style>{PAGE_CSS}</style>')


def top(host_expr: str = "") -> str:
    """The row above the card: the SelfMCP mark and, when given, this server's host."""
    host = f'<span class="host">{host_expr}</span>' if host_expr else ""
    return f'<div class="top">{brand_html(26)}{host}</div>'
