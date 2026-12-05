"""The real installer against a real, disposable VPS (ADR 0086, PLAN B2).

    uv run python tests/e2e/realvps/harness_realvps.py \
        install|owner|token|smoke|oauth|facts|load|restart

The server comes only from the environment, never from the repository:
``SELFMCP_REAL_VPS_HOST`` (IP address), ``SELFMCP_REAL_VPS_KEY`` (private key the provider
put on root; it becomes the installer key, so it keeps working for root and the admin
user), optional ``SELFMCP_REAL_VPS_USER`` (default root),
``SELFMCP_REAL_VPS_HOSTNAME_CHANGE=1`` (walk the hostname chain again),
``SELFMCP_REAL_VPS_CONNECTORS=1`` (full profile, ADR 0095: orchestrator + runner images,
host runner firewall, and the bigger-host memory limits of ``FULL_MEM_LIMITS``). Images:
``SELFMCP_APP_IMAGE`` / ``SELFMCP_VAULTD_IMAGE`` and, with connectors,
``SELFMCP_RUNNER_PYTHON_IMAGE`` / ``SELFMCP_RUNNER_NODE_IMAGE`` /
``SELFMCP_EGRESS_PROXY_IMAGE`` (built for the server's CPU; uploaded as gzip archives).

State lives in ``build/realvps/`` (git-ignored): installer home (known_hosts, state), image
archives, ``owner.txt`` (owner password, TOTP secret, recovery phrase and codes; 0600)
and ``token.txt`` (static MCP token; 0600). Nothing here prints a secret.

Real Let's Encrypt: the hostname chain issues staging first, then production, once;
``hostname.json`` on the server makes every re-run verify instead of issuing again.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "build" / "realvps"
HOME = STATE / "home"
OWNER_FILE = STATE / "owner.txt"
TOKEN_FILE = STATE / "token.txt"
RESULTS = STATE / "results"
DEPLOY_DIR = "/opt/selfmcp"
CALLBACK = "http://127.0.0.1:53682/callback"  # never listened on: the code is read from
#                                                the redirect's Location header


DEVICE = "real VPS smoke"  # one owner device, reused by every OAuth run
# ADR 0095: the 2 vCPU / 3.8 GB test host. The app sat at 267 of 350 MiB under load with
# no runner; the orchestrator peaked at 137 of 192 MiB on a local install (ADR 0032).
FULL_MEM_LIMITS = {"app": 768, "worker": 384, "orchestrator": 256}


def connectors_on() -> bool:
    return os.environ.get("SELFMCP_REAL_VPS_CONNECTORS") == "1"


class Skip(RuntimeError):
    """The environment does not name a real VPS."""


def env() -> tuple[str, Path, str]:
    host = os.environ.get("SELFMCP_REAL_VPS_HOST", "").strip()
    key = os.environ.get("SELFMCP_REAL_VPS_KEY", "").strip()
    if not host or not key:
        raise Skip("set SELFMCP_REAL_VPS_HOST and SELFMCP_REAL_VPS_KEY")
    path = Path(key).expanduser()
    if not path.is_file():
        raise Skip(f"SELFMCP_REAL_VPS_KEY is not a file: {path}")
    return host, path, os.environ.get("SELFMCP_REAL_VPS_USER", "root")


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)


def save_result(name: str, data: Any) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{name}.json").write_text(json.dumps(data, indent=2, default=str) + "\n")


# --------------------------------------------------------------------------- installer
def flow() -> Any:
    from selfmcp_installer.daemon import FlowContext, Host, SelfmcpHome

    _, key, _ = env()
    cur = Host.current()
    host = Host(kind=cur.kind, env={**cur.env, "HOME": str(HOME), "USERPROFILE": str(HOME)})
    home = SelfmcpHome.of(host, HOME / ".selfmcp")
    home.root.mkdir(parents=True, exist_ok=True)
    ctx = FlowContext(host=host, home=home, installer_version="0.1.0.dev0",
                      ssh_key_path=key, bundle_dir=ROOT / "deploy")
    ctx.extra["provision"] = {"images": images(), "tls_timeout": 300,
                              "healthz_timeout": 300,
                              # the panel's "change hostname": walk the chain again
                              "hostname_change": os.environ.get(
                                  "SELFMCP_REAL_VPS_HOSTNAME_CHANGE") == "1"}
    if connectors_on():
        ctx.extra["provision"].update(connectors=True, mem_limits=FULL_MEM_LIMITS)
    return ctx


def image_archive(ref: str, name: str) -> Path:
    """``docker save | gzip`` once per image id (``docker load`` reads gzip)."""
    image_id = subprocess.run(["docker", "image", "inspect", "-f", "{{.Id}}", ref],
                              check=True, text=True, capture_output=True).stdout.strip()
    target = STATE / "images" / f"{name}-{image_id.split(':')[-1][:16]}.tar.gz"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        with tmp.open("wb") as out:
            save = subprocess.Popen(["docker", "save", ref], stdout=subprocess.PIPE)
            subprocess.run(["gzip", "-1"], stdin=save.stdout, stdout=out, check=True)
            if save.wait() != 0:
                raise RuntimeError(f"docker save {ref} failed")
        tmp.rename(target)
    return target


def images() -> dict[str, Any]:
    app = os.environ.get("SELFMCP_APP_IMAGE", "selfmcp-app:realvps-amd64")
    vaultd = os.environ.get("SELFMCP_VAULTD_IMAGE", "selfmcp-vaultd:realvps-amd64")
    out = {"app": {"ref": app, "archive": image_archive(app, "app")},
           "vaultd": {"ref": vaultd, "archive": image_archive(vaultd, "vaultd")}}
    if connectors_on():
        for name, var, default in (
                ("runner_python", "SELFMCP_RUNNER_PYTHON_IMAGE",
                 "selfmcp-runner-python:realvps-amd64"),
                ("runner_node", "SELFMCP_RUNNER_NODE_IMAGE",
                 "selfmcp-runner-node:realvps-amd64"),
                ("egress_proxy", "SELFMCP_EGRESS_PROXY_IMAGE",
                 "selfmcp-egress-proxy:realvps-amd64")):
            ref = os.environ.get(var, default)
            out[name] = {"ref": ref, "archive": image_archive(ref, name.replace("_", "-"))}
    return out


def load_state(ctx: Any) -> Any:
    from selfmcp_installer.contracts.state import InstallState, Target

    host, _, user = env()
    state = ctx.home.load()
    if state is None:
        state = InstallState(installer_version="0.1.0.dev0", os="macos",
                             target=Target(mode="cloud", host=host, ssh_user=user))
        ctx.home.save(state)
    return state


async def install() -> dict[str, Any]:
    """Phases 1/3/4 exactly as the daemon runs them, key-only initial login."""
    from selfmcp_installer.contracts.phase import step
    from selfmcp_installer.provision import phase_set
    from selfmcp_installer.testing.fakes import FakeWizard

    ctx = flow()
    state = load_state(ctx)
    phases = {p.id: p for p in phase_set.phases(ctx)}
    wiz = FakeWizard(answers={"ssh": {"fingerprint_ok": "cannot_check"}})
    t0 = time.monotonic()
    out: dict[str, Any] = {}
    for pid in ("preflight", "ssh", "provision"):
        t1 = time.monotonic()
        state = await step(phases[pid], state, wiz)
        rec = state.phases[pid]
        out[pid] = {"status": rec.status, "message": rec.message, "detail": rec.detail,
                    "seconds": round(time.monotonic() - t1)}
        ctx.home.save(state)
        print(pid, rec.status, rec.message or "", flush=True)
        if rec.status != "done":
            break
    out["url"] = state.target.canonical_url
    out["seconds"] = round(time.monotonic() - t0)
    out["wizard"] = wiz.lines
    save_result("install", out)
    return out


async def admin(command: str, *, check: bool = False) -> Any:
    """A command on the server as the admin user (sudo), over the installer key."""
    from selfmcp_installer.provision.phase_set import Settings, SshServerState

    ctx = flow_light()
    sess = await SshServerState(ctx, Settings.of(ctx))._session()
    if sess is None:
        raise RuntimeError("no key session to the server (run install first)")
    async with sess:
        return await sess.run(command, check=check, time_limit=1800)


def flow_light() -> Any:
    """``flow()`` without building image archives (commands, owner, token)."""
    from selfmcp_installer.daemon import FlowContext, Host, SelfmcpHome

    _, key, _ = env()
    cur = Host.current()
    host = Host(kind=cur.kind, env={**cur.env, "HOME": str(HOME), "USERPROFILE": str(HOME)})
    home = SelfmcpHome.of(host, HOME / ".selfmcp")
    return FlowContext(host=host, home=home, installer_version="0.1.0.dev0",
                       ssh_key_path=key, bundle_dir=ROOT / "deploy")


def url() -> str:
    state = flow_light().home.load()
    if state is None or not state.target.canonical_url:
        raise RuntimeError("no canonical URL yet (run install first)")
    return str(state.target.canonical_url)


def origin() -> str:
    u = urlsplit(url())
    return f"{u.scheme}://{u.netloc}"


# --------------------------------------------------------------------------- owner
def read_owner() -> dict[str, str]:
    if not OWNER_FILE.exists():
        return {}
    out: dict[str, str] = {}
    for line in OWNER_FILE.read_text().splitlines():
        k, sep, v = line.partition(": ")
        if sep and not line.startswith("#"):
            out[k.strip()] = v.strip()
    return out


def _owner_text(d: dict[str, str]) -> str:
    head = ("# SelfMCP test owner on the disposable test VPS (ADR 0086). Local only,\n"
            "# git-ignored, mode 0600. Sign in at <url>/panel with password + TOTP code.\n")
    return head + "".join(f"{k}: {v}\n" for k, v in d.items())


async def owner() -> dict[str, Any]:
    """Owner with a generated password and TOTP through the real setup API."""
    import pyotp
    from pydantic import SecretStr

    from selfmcp_installer.provision.phase_set import Settings, SshServerState, SshSetupToken
    from selfmcp_installer.wizard.owner_api import HttpOwnerSetup

    ctx = flow_light()
    api = HttpOwnerSetup(url(), SshSetupToken(SshServerState(ctx, Settings.of(ctx))))
    status = await api.status()
    if status.owner_exists:
        have = read_owner()
        kept: dict[str, Any] = {"owner_exists": True, "file": bool(have.get("password")),
                                "totp": status.totp}
        save_result("owner", kept)
        return kept
    data = {"url": origin(), "panel": origin() + "/panel", "mcp": url(),
            "password": secrets.token_urlsafe(18)}
    write_private(OWNER_FILE, _owner_text(data))  # before the server knows it
    phrase = await api.create_owner(SecretStr(data["password"]), None)
    data["recovery_phrase"] = phrase.words.get_secret_value()
    write_private(OWNER_FILE, _owner_text(data))
    enr = await api.totp_begin()
    data["totp_secret"] = enr.secret.get_secret_value()
    data["totp_uri"] = enr.uri.get_secret_value()
    write_private(OWNER_FILE, _owner_text(data))
    code = pyotp.TOTP(data["totp_secret"]).now()
    conf = await api.totp_confirm(code)
    data["totp_last_step"] = str(int(time.time()) // 30)
    data["totp_recovery_codes"] = " ".join(c.get_secret_value() for c in conf.recovery_codes)
    write_private(OWNER_FILE, _owner_text(data))
    await api.set_statistics(False)
    after = await api.status()
    result: dict[str, Any] = {"owner_exists": after.owner_exists, "totp": after.totp,
              "totp_confirmed": conf.ok, "recovery_codes": len(conf.recovery_codes)}
    save_result("owner", result)
    return result


def fresh_totp() -> str:
    """A code from a 30 s step the server has not accepted yet (replay guard)."""
    import pyotp

    d = read_owner()
    last = int(d.get("totp_last_step") or 0)
    while int(time.time()) // 30 <= last:
        time.sleep(1)
    step = int(time.time()) // 30
    d["totp_last_step"] = str(step)
    write_private(OWNER_FILE, _owner_text(d))
    return str(pyotp.TOTP(d["totp_secret"]).at(step * 30))


# --------------------------------------------------------------------------- static token
async def token() -> dict[str, Any]:
    if TOKEN_FILE.exists():
        return {"token": "kept"}
    res = await admin(f"cd {DEPLOY_DIR} && docker compose exec -T app selfmcp token create "
                      "--label realvps-smoke --mode compact --expires 30d --family other",
                      check=True)
    tok = res.stdout.strip().splitlines()[-1].strip()
    if not tok or " " in tok:
        raise RuntimeError("the server did not print a token")
    write_private(TOKEN_FILE, tok + "\n")
    return {"token": "created"}


# --------------------------------------------------------------------------- MCP over HTTPS
def tls() -> ssl.SSLContext:
    """Public trust only (certifi), as an AI client on any laptop would check it."""
    import certifi

    return ssl.create_default_context(cafile=certifi.where())


def _rpc(resp: Any) -> dict[str, Any]:
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        for line in resp.text.splitlines():
            if line.startswith("data:") and line[5:].strip():
                return dict(json.loads(line[5:]))
        raise AssertionError(resp.text[:300])
    return dict(resp.json())


def _text(result: dict[str, Any]) -> str:
    return "\n".join(c.get("text", "") for c in result.get("content") or []
                     if c.get("type") == "text")


async def mcp_session(bearer: str, client: str) -> dict[str, Any]:
    """initialize -> tools/list -> overview -> search_tools, raw JSON-RPC (legacy era)."""
    import httpx

    out: dict[str, Any] = {}
    hdr = {"Authorization": f"Bearer {bearer}", "Accept": "application/json, text/event-stream"}
    async with httpx.AsyncClient(verify=tls(), timeout=60) as c:
        t0 = time.monotonic()
        r = await c.post(url(), headers=hdr, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": client, "version": "0"}}})
        out["initialize_ms"] = round((time.monotonic() - t0) * 1000)
        out["initialize_status"] = r.status_code
        body = _rpc(r)
        res = body.get("result") or {}
        out["protocol_version"] = res.get("protocolVersion")
        out["server_name"] = (res.get("serverInfo") or {}).get("name")
        out["instructions_chars"] = len(res.get("instructions") or "")
        sid = r.headers.get("mcp-session-id")
        if sid:
            hdr["Mcp-Session-Id"] = sid
        r = await c.post(url(), headers=hdr, json={"jsonrpc": "2.0",
                                                   "method": "notifications/initialized"})
        out["initialized_status"] = r.status_code
        r = await c.post(url(), headers=hdr, json={"jsonrpc": "2.0", "id": 2,
                                                   "method": "tools/list"})
        tools = [t["name"] for t in (_rpc(r).get("result") or {}).get("tools") or []]
        out["tools"] = tools
        for i, (name, args) in enumerate((("overview", {}),
                                          ("search_tools", {"query": "write a note"})), 3):
            t0 = time.monotonic()
            r = await c.post(url(), headers=hdr, json={
                "jsonrpc": "2.0", "id": i, "method": "tools/call",
                "params": {"name": name, "arguments": args}})
            b = _rpc(r)
            result = b.get("result") or {}
            out[name] = {"status": r.status_code, "is_error": bool(result.get("isError")),
                         "error": b.get("error"), "chars": len(_text(result)),
                         "ms": round((time.monotonic() - t0) * 1000),
                         "head": _text(result)[:160]}
    return out


async def sdk_session(bearer: str) -> dict[str, Any]:
    """The MCP SDK client in auto mode (modern era when the server offers it)."""
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    out: dict[str, Any] = {}
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {bearer}"},
                                  verify=tls(), timeout=httpx2.Timeout(30, read=120)) as h, \
            Client(streamable_http_client(url(), http_client=h), mode="auto") as client:
        out["protocol_version"] = client.protocol_version
        out["discover_ok"] = client.session.discover_result is not None
        out["tools"] = [t.name for t in (await client.list_tools()).tools]
        res = await client.call_tool("overview", {})
        out["overview_is_error"] = bool(res.is_error)
    return out


async def smoke() -> dict[str, Any]:
    import httpx

    bearer = TOKEN_FILE.read_text().strip()
    out: dict[str, Any] = {}
    async with httpx.AsyncClient(verify=tls(), timeout=30) as c:
        r = await c.get(origin() + "/healthz")
        out["healthz"] = {"status": r.status_code, "body": r.json()}
        r = await c.post(url(), json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        out["unauthenticated"] = {"status": r.status_code,
                                  "www_authenticate": r.headers.get("www-authenticate", "")}
    out["static_token"] = await mcp_session(bearer, "realvps-smoke")
    out["sdk_auto"] = await sdk_session(bearer)
    save_result("smoke", out)
    return out


# --------------------------------------------------------------------------- OAuth (DCR+PKCE)
class _Form(HTMLParser):
    """Inputs of the first POST form: hidden values, radio defaults, names seen."""

    def __init__(self) -> None:
        super().__init__()
        self.values: dict[str, str] = {}
        self.names: set[str] = set()
        # radio buttons and <select> options: (name, value, label text)
        self.options: list[tuple[str, str, str]] = []
        self._select = ""
        self._in = False
        self._done = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "form" and not self._done and a.get("method", "").lower() == "post":
            self._in = True
        if self._in and tag == "option" and self._select:
            self.options.append((self._select, a.get("value", ""), ""))
            return
        if not self._in or tag not in ("input", "select", "textarea", "button"):
            return
        name = a.get("name", "")
        if tag == "select":
            self._select = name
        if not name:
            return
        self.names.add(name)
        kind = a.get("type", "text").lower()
        if kind == "hidden" or (kind == "radio" and "checked" in a):
            self.values[name] = a.get("value", "")
        if kind == "radio":
            self.options.append((name, a.get("value", ""), ""))

    def handle_data(self, data: str) -> None:
        if self._in and self.options and data.strip():
            n, v, label = self.options[-1]
            self.options[-1] = (n, v, (label + " " + data.strip()).strip())

    def handle_endtag(self, tag: str) -> None:
        if tag == "select":
            self._select = ""
        if tag == "form" and self._in:
            self._in, self._done = False, True


def form_of(html: str) -> _Form:
    f = _Form()
    f.feed(html)
    return f


async def oauth() -> dict[str, Any]:
    """What claude.ai/Claude Code do: 401 -> PRM -> AS metadata -> DCR -> authorize (owner
    password + TOTP, device picker) -> code with PKCE -> token -> MCP -> refresh."""
    import httpx

    out: dict[str, Any] = {}
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()
                                         ).rstrip(b"=").decode()
    state = secrets.token_urlsafe(12)
    d = read_owner()
    async with httpx.AsyncClient(verify=tls(), timeout=60, follow_redirects=False) as c:
        r = await c.post(url(), json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        m = re.search(r'resource_metadata="([^"]+)"', r.headers.get("www-authenticate", ""))
        assert r.status_code == 401 and m, (r.status_code, r.headers)
        prm = (await c.get(m.group(1))).json()
        out["resource"] = prm.get("resource")
        asm = (await c.get(prm["authorization_servers"][0].rstrip("/")
                           + "/.well-known/oauth-authorization-server")).json()
        out["as_issuer"] = asm.get("issuer")
        out["pkce_methods"] = asm.get("code_challenge_methods_supported")
        r = await c.post(asm["registration_endpoint"], json={
            "client_name": "SelfMCP real VPS smoke", "redirect_uris": [CALLBACK],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none"})
        out["dcr_status"] = r.status_code
        client_id = r.json()["client_id"]
        q = {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
             "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
             "resource": prm["resource"]}
        r = await c.get(asm["authorization_endpoint"] + "?" + urlencode(q))
        out["authorize_get"] = r.status_code
        f = form_of(r.text)
        body = {**f.values, "action": "approve", "preset": "full", "mode": "compact",
                "label": "real VPS smoke", "password": d["password"], "totp": fresh_totp()}
        # what a browser sends with the owner's form post (CSRF: Origin + Sec-Fetch-Site)
        browser = {"Origin": origin(), "Sec-Fetch-Site": "same-origin"}
        r = await c.post(asm["authorization_endpoint"], data=body, headers=browser)
        out["login_status"] = r.status_code
        if r.status_code == 200:  # step 2: device picker
            f2 = form_of(r.text)
            out["device_picker"] = sorted(f2.names)
            known = [v for n, v, label in f2.options
                     if n == "device" and v != "new" and DEVICE in label]
            body2 = {**f2.values, "action": "approve", "device": known[0] if known else "new",
                     "device_name": DEVICE, "device_kind": "computer"}
            out["device"] = "existing" if known else "new"
            r = await c.post(asm["authorization_endpoint"], data=body2, headers=browser)
        if r.status_code != 302:
            err = re.findall(r'class="(?:err|error)[^"]*"[^>]*>([^<]+)', r.text)
            raise AssertionError((r.status_code, err or r.text[-600:]))
        loc = urlsplit(r.headers["location"])
        params = {k: v[0] for k, v in parse_qs(loc.query).items()}
        assert params.get("state") == state and "code" in params, params.keys()
        out["iss_in_redirect"] = params.get("iss") == asm.get("issuer")
        r = await c.post(asm["token_endpoint"], data={
            "grant_type": "authorization_code", "code": params["code"],
            "redirect_uri": CALLBACK, "client_id": client_id, "code_verifier": verifier,
            "resource": prm["resource"]})
        out["token_status"] = r.status_code
        tok = r.json()
        out["token_type"] = tok.get("token_type")
        out["expires_in"] = tok.get("expires_in")
        out["has_refresh"] = bool(tok.get("refresh_token"))
    out["mcp"] = await mcp_session(tok["access_token"], "realvps-oauth")
    async with httpx.AsyncClient(verify=tls(), timeout=60) as c:
        r = await c.post(asm["token_endpoint"], data={
            "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
            "client_id": client_id, "resource": prm["resource"]})
        out["refresh_status"] = r.status_code
        fresh = r.json()
        out["refresh_rotated"] = fresh.get("refresh_token") not in (None, tok["refresh_token"])
        out["after_refresh"] = (await mcp_session(fresh["access_token"], "realvps-oauth")
                                )["initialize_status"]
        # A replayed code is refused and revokes what it issued (OAuth 2.1 §4.1.3).
        r = await c.post(asm["token_endpoint"], data={
            "grant_type": "authorization_code", "code": params["code"],
            "redirect_uri": CALLBACK, "client_id": client_id, "code_verifier": verifier,
            "resource": prm["resource"]})
        out["code_reuse_status"] = r.status_code
        out["after_code_reuse"] = (await mcp_session(fresh["access_token"], "realvps-oauth")
                                   )["initialize_status"]
    save_result("oauth", out)
    return out


# --------------------------------------------------------------------------- host facts
FACTS = {
    "os": "grep -E '^(PRETTY_NAME|VERSION_ID)=' /etc/os-release",
    "kernel": "uname -r",
    "free_m": "free -m",
    "swap": "swapon --show --noheadings",
    "docker": "docker version --format '{{.Server.Version}}'",
    "compose_ps": f"cd {DEPLOY_DIR} && docker compose ps --format "
                  "'{{.Service}} {{.State}} {{.Health}}'",
    "docker_stats": "docker stats --no-stream --format '{{.Name}} {{.MemUsage}} {{.CPUPerc}}'",
    "sshd": "sshd -T | grep -Ei '^(passwordauthentication|kbdinteractiveauthentication|"
            "permitrootlogin|pubkeyauthentication) '",
    "ufw": "ufw status verbose",
    "fail2ban": "fail2ban-client status sshd",
    "unattended": "apt-config dump Unattended-Upgrade | grep -E 'Origins|Reboot'",
    "hostname_json": f"cat {DEPLOY_DIR}/hostname.json",
    "vaultd_exclusive": f"cd {DEPLOY_DIR} && docker compose logs vaultd 2>&1 | "
                        "grep -o 'exclusive[^,}]*' | tail -1",
    "listeners": "ss -Htln",
    "published": "docker ps --format '{{.Names}} {{.Ports}}'",
    "disk": "df -h /",
    "runner_fw": "systemctl is-active selfmcp-runner-fw || true",
    "mem_limits": "docker inspect -f '{{.Name}} {{.HostConfig.Memory}}' "
                  "$(docker ps -q --filter label=com.docker.compose.project=selfmcp)",
    "uptime": "uptime",
}


async def facts() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, cmd in FACTS.items():
        res = await admin(cmd)
        out[k] = (res.stdout or res.stderr).strip()
    save_result(f"facts-{time.strftime('%H%M%S')}", out)
    return out


SAMPLE = ("for i in $(seq {n}); do "
          "echo \"M $(free -m | awk 'NR==2{{print $3, $7}}') "
          "$(free -m | awk 'NR==3{{print $3}}')\"; "
          "docker stats --no-stream --format 'S {{{{.Name}}}} {{{{.MemUsage}}}}'; sleep 1; done")


def _mib(text: str) -> float:
    m = re.match(r"([\d.]+)\s*([KMG]i?B)", text.strip())
    if not m:
        return 0.0
    unit = {"KiB": 1 / 1024, "KB": 1 / 1024, "MiB": 1, "MB": 1, "GiB": 1024, "GB": 1024}
    return float(m.group(1)) * unit.get(m.group(2), 1)


async def load(calls: int = 300, concurrency: int = 10) -> dict[str, Any]:
    """Memory (host ``free -m`` + ``docker stats``) while ``calls`` MCP ``overview`` /
    ``search_tools`` calls run ``concurrency`` at a time with the static token."""
    import httpx

    bearer = TOKEN_FILE.read_text().strip()
    hdr = {"Authorization": f"Bearer {bearer}",
           "Accept": "application/json, text/event-stream"}
    lat: list[float] = []
    errors = 0
    sem = asyncio.Semaphore(concurrency)

    async def one(c: Any, i: int) -> None:
        nonlocal errors
        name, args = (("overview", {}) if i % 2 else
                      ("search_tools", {"query": f"note number {i}"}))
        async with sem:
            t0 = time.monotonic()
            try:
                r = await c.post(url(), headers=hdr, json={
                    "jsonrpc": "2.0", "id": i, "method": "tools/call",
                    "params": {"name": name, "arguments": args}})
                ok = r.status_code == 200 and not (_rpc(r).get("result") or {}).get("isError")
            except Exception:
                ok = False
            lat.append(time.monotonic() - t0)
            errors += 0 if ok else 1

    async def calls_run() -> float:
        async with httpx.AsyncClient(verify=tls(), timeout=120) as c:
            r = await c.post(url(), headers=hdr, json={
                "jsonrpc": "2.0", "id": 0, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "realvps-load", "version": "0"}}})
            if sid := r.headers.get("mcp-session-id"):
                hdr["Mcp-Session-Id"] = sid
            await c.post(url(), headers=hdr, json={"jsonrpc": "2.0",
                                                   "method": "notifications/initialized"})
            t0 = time.monotonic()
            await asyncio.gather(*(one(c, i) for i in range(1, calls + 1)))
        return time.monotonic() - t0

    sampler = asyncio.create_task(admin(SAMPLE.format(n=40)))
    await asyncio.sleep(3)
    took = await calls_run()
    raw = (await sampler).stdout
    host_used, avail, swap, per = [], [], [], {}  # type: ignore[var-annotated]
    for line in raw.splitlines():
        parts = line.split()
        if line.startswith("M ") and len(parts) == 4:
            host_used.append(int(parts[1]))
            avail.append(int(parts[2]))
            swap.append(int(parts[3]))
        elif line.startswith("S ") and len(parts) >= 3:
            per.setdefault(parts[1], []).append(_mib(parts[2]))
    lat.sort()
    out = {"calls": calls, "concurrency": concurrency, "errors": errors,
           "seconds": round(took, 1), "rps": round(calls / took, 1),
           "p50_ms": round(lat[len(lat) // 2] * 1000), "p95_ms":
           round(lat[int(len(lat) * 0.95)] * 1000),
           "host_used_mb_max": max(host_used, default=0),
           "host_available_mb_min": min(avail, default=0), "swap_used_mb_max":
           max(swap, default=0),
           "containers_mib_max": {k: round(max(v), 1) for k, v in sorted(per.items())}}
    save_result("load", out)
    return out


async def restart() -> dict[str, Any]:
    """``docker compose restart`` and a host reboot: the stack comes back on its own."""
    import httpx

    out: dict[str, Any] = {}

    async def back(budget: float) -> float:
        t0 = time.monotonic()
        while time.monotonic() - t0 < budget:
            try:
                async with httpx.AsyncClient(verify=tls(), timeout=5) as c:
                    if (await c.get(origin() + "/healthz")).status_code == 200:
                        return round(time.monotonic() - t0, 1)
            except httpx.HTTPError:
                pass
            await asyncio.sleep(2)
        raise TimeoutError(f"no healthz within {budget} s")

    await admin(f"cd {DEPLOY_DIR} && docker compose restart", check=True)
    out["compose_restart_s"] = await back(300)
    out["after_compose_restart"] = (await mcp_session(TOKEN_FILE.read_text().strip(),
                                                      "realvps-restart"))["initialize_status"]
    await admin("systemd-run --on-active=2 /bin/systemctl reboot")
    await asyncio.sleep(15)
    out["reboot_s"] = await back(600) + 15
    out["after_reboot"] = (await mcp_session(TOKEN_FILE.read_text().strip(),
                                             "realvps-reboot"))["initialize_status"]
    f = await facts()
    out["services_after_reboot"] = f["compose_ps"]
    out["ufw_after_reboot"] = f["ufw"].splitlines()[0]
    out["swap_after_reboot"] = f["swap"]
    save_result("restart", out)
    return out


def main(argv: list[str]) -> int:
    cmds = {"install": install, "owner": owner, "token": token, "smoke": smoke,
            "oauth": oauth, "facts": facts, "load": load, "restart": restart}
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd not in cmds:
        print(__doc__)
        return 2
    try:
        out = asyncio.run(cmds[cmd]())
    except Skip as e:
        print(f"skipped: {e}")
        return 3
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
