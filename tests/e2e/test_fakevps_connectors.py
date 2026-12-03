"""``make fakevps-e2e``, connector part (PLAN M2a C2-C4, F7; ADR 0032).

Runs after ``test_fakevps.py`` on the same bed (provisioning again changes nothing). Proves
the hub -> runner path on the deployed stack: the orchestrator service, runners started
through its API, tools served through the real front + gateway + connector hub, an
on-demand fixture, mail x2 against GreenMail through the egress proxy, a multi-step login
through the setup page, events -> instance-bound rules, packet probes from a runner
network with the host firewall on, bridge socket isolation, and ``docker stats``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shlex
import time
from collections.abc import Callable
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.environ.get("SELFMCP_FAKEVPS_E2E") != "1",
                       reason="set by `make fakevps-e2e` (needs Docker)"),
]

MAIL_CFG = {"provider": "custom", "imap_port": 3993, "smtp_port": 3465,
            "smtp_security": "ssl", "imap_host": "imap.mail.example.org",
            "smtp_host": "smtp.mail.example.org", "poll_interval_s": 15}
LOGIN_ANSWERS = [{"phone": "+15551234567"}, {"code": "24680"},
                 {"password": "fixture-cloud-pass"}]
LOGIN_API_SECRET = "fx-api-" + secrets.token_hex(6)


def wait_for(fn: Callable[[], Any], timeout: float, every: float = 2.0) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(every)
    raise AssertionError(f"condition not met in {timeout:.0f} s (last: {str(last)[-800:]})")


@pytest.fixture(scope="module")
def h() -> Any:
    import harness  # tests/fake_vps/harness.py (path set in conftest)

    return harness


@pytest.fixture(scope="module")
def bed(h: Any) -> dict[str, Any]:
    from selfmcp_installer.provision import provision

    res = asyncio.run(provision(h.config()))
    assert res.unavailable == [], res.to_json()
    token = h.static_token()
    assert token
    return {"token": token}


def sh(h: Any, command: str) -> str:
    return str(asyncio.run(h.admin_run(command)))


def cli(h: Any, args: str, stdin: list[str] | None = None) -> Any:
    feed = f"printf '%s\\n' {' '.join(shlex.quote(x) for x in stdin)} | " if stdin else ""
    out = sh(h, f"cd /opt/selfmcp && {feed}docker compose exec -T app selfmcp connector "
                f"{args} 2>&1")
    starts = [i for i in (out.find("{"), out.find("[")) if i >= 0]
    try:
        return json.loads(out[min(starts):])
    except ValueError:
        raise AssertionError(f"selfmcp connector {args}: {out[-1500:]}") from None


def instances(h: Any) -> dict[str, dict[str, Any]]:
    return {i["instance"]: i for i in cli(h, "list")}


def steps(h: Any, bed: dict[str, Any], plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
    os.environ["PROBE_STEPS"] = json.dumps(plan)
    try:
        res = h.run_probe(token=bed["token"], extra_env=("PROBE_STEPS",))
    finally:
        os.environ.pop("PROBE_STEPS", None)
    return list(res["steps"])


def search_until(h: Any, bed: dict[str, Any], query: str, ns: str, suffix: str,
                 timeout: float = 90) -> None:
    def found() -> bool:
        res = steps(h, bed, [{"op": "search", "query": query, "upstream": ns}])
        return any(n.endswith(suffix) for n in res[0].get("names", []))
    wait_for(found, timeout, every=4)


def app_logs(h: Any) -> str:
    return str(h.compose_on_bed("logs --no-color app 2>&1"))


def notes(h: Any, text: str) -> int:
    """Log-sink notification lines (core template ``<title>: <preview>``) with ``text``."""
    return sum(1 for ln in app_logs(h).splitlines() if text in ln)


# ---------------------------------------------------------------- stack


def test_orchestrator_service_is_up(h: Any, bed: dict[str, Any]) -> None:
    ps = h.compose_on_bed("ps --format '{{.Service}} {{.Health}}' 2>&1")
    assert re.search(r"^orchestrator healthy$", ps, re.M), ps
    health = json.loads(h.app_exec(
        "python -c \"import urllib.request;print(urllib.request.urlopen("
        "'http://orchestrator:8090/healthz',timeout=5).read().decode())\""))
    assert health["socket_mode"] == "subpath", health  # Engine >= 26 on the bed
    # the app reaches the orchestrator only with its token
    code = h.app_exec("python -c \"import urllib.request,urllib.error\ntry:\n"
                      " urllib.request.urlopen('http://orchestrator:8090/runners',timeout=5)\n"
                      "except urllib.error.HTTPError as e: print(e.code)\"").strip()
    assert code == "401", code
    assert "SELFMCP-INPUT" in sh(h, "sudo -n iptables -w -S INPUT")
    assert "SELFMCP-ALLOW" in sh(h, "sudo -n iptables -w -S DOCKER-USER")


# ---------------------------------------------------------------- on-demand fixture


def test_on_demand_fixture_served_through_the_hub(h: Any, bed: dict[str, Any]) -> None:
    if "u_echo" not in instances(h):
        out = cli(h, "install /opt/e2e/fx-echo.yaml --ns echo --accept-effects")
        assert out["state"] == "ready", out
    search_until(h, bed, "echo text back", "echo", "echo")
    res = steps(h, bed, [{"op": "search", "query": "echo text back", "upstream": "echo"},
                         {"op": "call", "upstream": "echo", "suffix": "echo",
                          "arguments": {"text": "ping-runner"}},
                         {"op": "call", "upstream": "echo", "suffix": "add",
                          "arguments": {"a": 2, "b": 40}}])
    assert not res[1]["is_error"] and "ping-runner" in res[1]["text"], res
    assert not res[2]["is_error"] and "42" in res[2]["text"], res
    ps = sh(h, "docker ps --filter name=selfmcp-run-u_echo --format '{{.Names}}'")
    assert "selfmcp-run-u_echo" in ps  # started on demand by the call


# ---------------------------------------------------------------- events -> rule (burst)


def test_service_events_reach_instance_bound_rule(h: Any, bed: dict[str, Any]) -> None:
    if "u_burst" not in instances(h):
        out = cli(h, "install /opt/e2e/fx-burst.yaml --ns burst --accept-effects")
        assert out["state"] == "running", out
    if "u_burst2" not in instances(h):
        cli(h, "install /opt/e2e/fx-burst.yaml --ns burst2 --accept-effects")
    cli(h, "rule-add u_burst burst.note")
    search_until(h, bed, "burst events", "burst", "burst")
    search_until(h, bed, "burst events", "burst2", "burst")
    line = "Event burst fixture: new burst[.]note"  # URLs defanged
    before = notes(h, line)
    for ns in ("burst", "burst2"):
        res = steps(h, bed, [{"op": "search", "query": "burst events", "upstream": ns},
                             {"op": "call", "upstream": ns, "suffix": "burst",
                              "arguments": {"count": 3, "kind": "note", "size": 8}}])
        assert not res[1]["is_error"], res
    # both emitted 3 notes; only the instance the rule is bound to notifies
    wait_for(lambda: notes(h, line) >= before + 3, 60)
    time.sleep(8)  # give the other instance's events time to arrive (they must not notify)
    assert notes(h, line) == before + 3, notes(h, line) - before
    # remove both: the service budget (300 MB) then fits mail x2 (2 x 128 MB)
    for i in ("u_burst", "u_burst2"):
        cli(h, f"remove {i}")


# ---------------------------------------------------------------- mail x2 vs GreenMail


def _send_mail(h: Any, to: str, subject: str) -> None:
    code = ("import smtplib\nfrom email.message import EmailMessage\nm=EmailMessage()\n"
            f"m['From']='carol@example.test';m['To']='{to}';m['Subject']='{subject}'\n"
            "m.set_content('hello from the fake VPS e2e')\n"
            "s=smtplib.SMTP('smtp.mail.example.org',3025,timeout=20);s.send_message(m);s.quit()")
    sh(h, f"docker run --rm --network {h.MAIL_NET} --entrypoint python {h.APP_IMAGE} "
          f"-c {shlex.quote(code)}")


def test_mail_two_instances_against_greenmail(h: Any, bed: dict[str, Any]) -> None:
    have = instances(h)
    for ns, user, pw in (("mail1", "alice@example.test", "alice-pass"),
                         ("mail2", "bob@example.test", "bob-pass")):
        if f"u_{ns}" in have:
            continue
        cfg = " ".join(f"--config {k}={v}" for k, v in {**MAIL_CFG, "email": user}.items())
        out = cli(h, f"install /opt/e2e/mail.yaml --ns {ns} {cfg} --secret app_password "
                     "--accept-effects", stdin=[pw])
        assert out["state"] == "running", out
    wait_for(lambda: all(instances(h)[i]["state"] == "running" for i in ("u_mail1", "u_mail2")),
             60)
    cli(h, "rule-add u_mail1 mail.received")
    before = notes(h, "Mail: new mail[.]received")
    subject = "e2e-" + secrets.token_hex(4)
    _send_mail(h, "alice@example.test", subject)
    search_until(h, bed, "search mail inbox", "mail1", "search")
    hit = steps(h, bed, [{"op": "search", "query": "search mail", "upstream": "mail1"},
                         {"op": "call", "upstream": "mail1", "suffix": "search",
                          "arguments": {"subject": subject}}])[1]
    assert not hit["is_error"] and subject in json.dumps(hit), hit
    miss = steps(h, bed, [{"op": "search", "query": "search mail", "upstream": "mail2"},
                          {"op": "call", "upstream": "mail2", "suffix": "search",
                           "arguments": {"subject": subject}}])[1]
    assert not miss["is_error"] and subject not in json.dumps(miss), miss
    # mail.received (poll 15 s) -> event -> the rule bound to u_mail1 -> log sink line;
    # sensitive event, previews off: the subject never reaches the notification text
    wait_for(lambda: notes(h, "Mail: new mail[.]received") > before, 120, every=5)
    assert subject not in "\n".join(ln for ln in app_logs(h).splitlines()
                                     if "Mail: new" in ln)


# ---------------------------------------------------------------- multi-step login


def test_multi_step_login_through_the_setup_page(h: Any, bed: dict[str, Any]) -> None:
    if "u_login" not in instances(h):
        out = cli(h, "install /opt/e2e/fx-login.yaml --ns login --accept-effects")
        assert out["state"] == "needs_config", out
    pw_file = h.STATE / "owner-password"
    totp_file = h.STATE / "owner-totp"
    pw = "e2e-" + secrets.token_urlsafe(16)
    out = sh(h, "cd /opt/selfmcp && printf '%s\\n' " + shlex.quote(pw) +
             " | docker compose exec -T app selfmcp admin bootstrap --token-file "
             "/tmp/e2e-owner.token --password-stdin 2>&1")
    m = re.search(r"secret=([A-Z2-7]+)", out)
    if m:  # a fresh bed: this run created the owner
        pw_file.write_text(pw)
        totp_file.write_text(m.group(1))
        os.chmod(pw_file, 0o600)
        os.chmod(totp_file, 0o600)
    assert totp_file.exists(), f"no owner credentials: {out[-300:]}"
    spec = {"instance": "u_login", "password": pw_file.read_text(),
            "totp_secret": totp_file.read_text(), "secrets": {"api_secret": LOGIN_API_SECRET},
            "answers": LOGIN_ANSWERS}
    os.environ["PROBE_SETUP"] = json.dumps(spec)
    try:
        res = h.run_probe(extra_env=("PROBE_SETUP",))["setup"]
    finally:
        os.environ.pop("PROBE_SETUP", None)
    assert res.get("views") == ["config", "step:phone", "step:code", "step:password", "done"], \
        res
    wait_for(lambda: instances(h)["u_login"]["state"] == "ready", 30)
    query = "fixture account logged in"
    search_until(h, bed, query, "login", "whoami")
    who = steps(h, bed, [{"op": "search", "query": query, "upstream": "login"},
                         {"op": "call", "upstream": "login", "suffix": "whoami"}])[1]
    assert not who["is_error"] and "logged in" in who["text"], who
    logs = app_logs(h) + h.compose_on_bed("logs --no-color orchestrator 2>&1")
    for planted in ("24680", "fixture-cloud-pass", LOGIN_API_SECRET, "+15551234567"):
        assert planted not in logs, planted


# ---------------------------------------------------------------- packet probes


PROBE = r"""
import json, socket, sys
out = {}
for name, host, port in json.loads(sys.argv[1]):
    s = socket.socket(); s.settimeout(3)
    try:
        s.connect((host, port)); out[name] = "open"
    except OSError as e:
        out[name] = type(e).__name__
    finally:
        s.close()
try:
    socket.getaddrinfo("example.org", 443); out["dns"] = "resolved"
except OSError as e:
    out["dns"] = type(e).__name__
def connect(proxy, target):
    s = socket.create_connection((proxy, 3128), timeout=5)
    s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    line = s.recv(200).split(b"\r\n")[0].decode(); s.close(); return line
p = sys.argv[2]
out["proxy_allowed"] = connect(p, "imap.mail.example.org:3993")
out["proxy_denied"] = connect(p, "example.com:443")
out["proxy_metadata"] = connect(p, "169.254.169.254:80")
print(json.dumps(out))
"""


def _inspect(h: Any, what: str, fmt: str) -> str:
    return sh(h, f"docker inspect -f {shlex.quote(fmt)} {what}").strip()


def test_allow_runner_network_reaches_only_its_proxy(h: Any, bed: dict[str, Any]) -> None:
    net = "selfmcp-rn-u_mail1"
    netinfo = json.loads(sh(h, f"docker network inspect {net}"))[0]
    gateway = netinfo["IPAM"]["Config"][0]["Gateway"]
    proxy_ip = next(c["IPv4Address"].split("/")[0] for c in netinfo["Containers"].values()
                    if c["Name"] == "selfmcp-egress-proxy")
    ip_of = {}
    for svc in ("app", "postgres", "orchestrator"):
        cid = h.compose_on_bed(f"ps -q {svc}").strip()
        ip_of[svc] = _inspect(h, cid, "{{range .NetworkSettings.Networks}}{{.IPAddress}} "
                                       "{{end}}").split()[0]
    mail2 = _inspect(h, "selfmcp-run-u_mail2",
                     "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}")
    host_ip = sh(h, "ip -4 -o addr show eth0 | awk '{print $4}' | cut -d/ -f1").strip()
    targets = [("gw_ssh", gateway, 22), ("gw_app", gateway, 8000), ("gw_random", gateway, 4567),
               ("host_ssh", host_ip, 22), ("host_https", host_ip, 443),
               ("app", ip_of["app"], 8000), ("db", ip_of["postgres"], 5432),
               ("orchestrator", ip_of["orchestrator"], 8090), ("other_runner", mail2, 9),
               ("metadata", "169.254.169.254", 80), ("internet", "1.1.1.1", 443),
               ("dns_ip", "8.8.8.8", 53), ("proxy", proxy_ip, 3128)]
    dns = json.loads(_inspect(h, "selfmcp-run-u_mail1", "{{json .HostConfig.Dns}}")) or []
    dns_args = " ".join(f"--dns {d}" for d in dns)  # the same resolver setup as a runner
    out = json.loads(sh(h, f"docker run --rm --network {net} {dns_args} --entrypoint python3 "
                           f"{h.RUNNER_E2E} -c {shlex.quote(PROBE)} "
                           f"{shlex.quote(json.dumps(targets))} {proxy_ip}"))
    print(json.dumps(out, indent=1))
    assert out.pop("proxy") == "open"
    assert out.pop("dns") != "resolved"
    assert " 200" in out.pop("proxy_allowed")
    for k in ("proxy_denied", "proxy_metadata"):
        assert " 200" not in out.pop(k), k
    assert all(v != "open" for v in out.values()), out


def test_bridge_socket_isolation(h: Any, bed: dict[str, Any]) -> None:
    mounts = json.loads(_inspect(h, "selfmcp-run-u_mail1", "{{json .Mounts}}"))
    bridge = [m for m in mounts if m.get("Destination") == "/run/bridge"]
    assert bridge and bridge[0]["Name"] == "selfmcp-bridge-sockets", mounts
    spec = json.loads(_inspect(h, "selfmcp-run-u_mail1", "{{json .HostConfig.Mounts}}"))
    sub = [m for m in spec if m.get("Target") == "/run/bridge"]
    assert sub[0]["VolumeOptions"]["Subpath"] == "u_mail1", sub  # own directory only
    code = ("import http.client,socket\nclass C(http.client.HTTPConnection):\n"
            " def connect(self):\n  self.sock=socket.socket(socket.AF_UNIX);"
            "self.sock.connect('/run/selfmcp-bridge/u_mail1/bridge.sock')\n"
            "c=C('bridge');c.request('POST','/mcp',body=b'{}');print(c.getresponse().status)")
    assert h.app_exec(f"python -c {shlex.quote(code)}").strip() == "401"  # no token, no call
    ro = h.app_exec("touch /run/selfmcp-bridge/x 2>&1 || echo read-only")
    assert "read-only" in ro.lower(), ro


# ---------------------------------------------------------------- memory


def test_docker_stats_with_two_mail_services(h: Any, bed: dict[str, Any]) -> None:
    path = h.docker_stats()
    text = path.read_text()
    print("\n" + text)
    assert "selfmcp-run-u_mail1" in text and "selfmcp-run-u_mail2" in text, text
    assert "selfmcp-egress-proxy" in text and "orchestrator" in text, text
    (h.STATE / "artifacts" / "docker-stats-connectors.txt").write_text(text)
