"""SelfMCP Cloud on a fake VPS (ADR 0104): host setup -> console (password + TOTP) ->
invites -> two testers sign up -> each sets up the owner on their own server -> an MCP call
on each through the front proxy; tenant A cannot reach tenant B (containers, networks,
volumes, loopback ports); suspend/resume; delete to the trash and purge.

``SELFMCP_CLOUD_E2E=1`` (``make cloud-e2e``); ``CLOUD_E2E_KEEP=1`` keeps the bed."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator

import pytest

pytestmark = [pytest.mark.e2e,
              pytest.mark.skipif(os.environ.get("SELFMCP_CLOUD_E2E") != "1",
                                 reason="SELFMCP_CLOUD_E2E=1 runs the cloud e2e (fake VPS)")]

import cloud_bed as bed  # noqa: E402
from cloud_client import (  # noqa: E402
    Console,
    connect,
    mcp_call,
    owner_setup,
    signup,
)

D = bed.DOMAIN
PW = "console-pass-" + "x" * 8


@pytest.fixture(scope="module")
def host() -> Iterator[dict[str, str]]:
    if os.environ.get("CLOUD_E2E_REUSE") != "1":
        bed.down()
        bed.up()
    bed.install_docker()
    bed.host_units()
    bed.load_images()
    out = bed.host_install()
    m = re.search(r"https://admin\.[^\s]+/setup\?t=[A-Za-z0-9_-]+", out)
    yield {"install": out, "link": m.group(0) if m else ""}
    if os.environ.get("CLOUD_E2E_KEEP") != "1":
        bed.down()


def client():  # type: ignore[no-untyped-def]
    return connect("127.0.0.1", bed.HTTPS_PORT, verify=False)


def test_cloud_end_to_end(host: dict[str, str]) -> None:
    report: dict[str, object] = {}
    assert host["link"], host["install"][-1500:]
    c = client()
    # ---- landing + console
    r = c.get(f"https://{D}/")
    assert r.status_code == 200 and "Join the beta" in r.text
    assert c.get(f"https://{D}/internal/tls-ask?domain=x").status_code == 404
    con = Console(c, f"admin.{D}")
    secret = con.setup(host["link"], PW)
    con.login(PW, secret)
    code = con.invite("for the e2e", uses=2)

    # ---- two testers
    testers = {}
    for name in ("alpha", "bravo"):
        tc = client()
        res = signup(tc, D, code, name)
        assert res["status"] == "ready", (res["error"], res["steps"])
        assert res["link"].startswith(f"https://{name}.{D}/_cloud/welcome/#t=")
        setup = owner_setup(tc, res["link"], f"tester-{name}-password")
        assert setup["phrase_words"] >= 12 and setup["token_used_up"]
        token = bed.static_token(f"smt-{name}")
        call = mcp_call(tc, f"https://{name}.{D}/mcp", token)
        assert call["overview_error"] is False and call["overview_chars"] > 0, call
        assert "search_tools" in call["tools"] or "call_tool" in call["tools"], call
        testers[name] = {"token": token, "mcp": call}
    # a third sign-up with the used-up invite is refused
    r = client().post(f"https://{D}/join", data={"code": code})
    assert r.status_code == 400 and "not valid" in r.text
    # the counts endpoint stays inside the host
    assert c.get(f"https://alpha.{D}/_cloud/usage").status_code == 404
    usage = json.loads(bed.bed(
        "docker exec smt-alpha-app-1 sh -c 'python -c \"import os,urllib.request as u;"
        "print(u.urlopen(u.Request(\\\"http://127.0.0.1:8000/_cloud/usage\\\",headers={"
        "\\\"Authorization\\\":\\\"Bearer \\\"+os.environ[\\\"SELFMCP_CLOUD_USAGE_TOKEN\\\"]})"
        ").read().decode())\"'"))
    assert usage["owner"] is True and usage["calls_24h"] >= 1, usage
    report["usage_alpha"] = usage

    # ---- isolation: alpha's app cannot reach bravo's containers, ports, names, volumes
    ips = {svc: bed.bed(f"docker inspect -f '{{{{range .NetworkSettings.Networks}}}}"
                        f"{{{{.IPAddress}}}} {{{{end}}}}' smt-bravo-{svc}-1").split()
           for svc in ("app", "postgres")}
    gw = bed.bed("docker network inspect smt-alpha_edge -f "
                 "'{{range .IPAM.Config}}{{.Gateway}}{{end}}'").strip()
    bravo_port = bed.bed("grep ^SELFMCP_LOCAL_PORT= /opt/selfmcp-cloud/tenants/bravo/.env"
                         ).strip().split("=")[1]
    targets = [(ip, 8000) for ip in ips["app"]] + [(ip, 5432) for ip in ips["postgres"]]
    targets += [("127.0.0.1", int(bravo_port)), (gw, int(bravo_port)), (gw, 8700),
                (gw, 8701)]
    probe = ("import socket,sys,json\nout={}\n"
             f"for h,p in {targets!r}:\n"
             "    s=socket.socket(); s.settimeout(3)\n"
             "    try:\n        s.connect((h,p)); out[f'{h}:{p}']='OPEN'\n"
             "    except Exception as e:\n        out[f'{h}:{p}']=type(e).__name__\n"
             "for n in ('smt-bravo-app-1','smt-bravo-postgres-1','provisioner'):\n"
             "    try:\n        socket.gethostbyname(n); out[n]='RESOLVES'\n"
             "    except Exception:\n        out[n]='no'\n"
             "print(json.dumps(out))\n")
    reach = json.loads(bed.bed(f"docker exec -i smt-alpha-app-1 python - <<'EOF'\n{probe}EOF"))
    report["isolation"] = reach
    assert "OPEN" not in reach.values() and "RESOLVES" not in reach.values(), reach
    nets = bed.bed("docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} "
                   "{{end}}' smt-alpha-app-1 smt-alpha-worker-1 smt-alpha-orchestrator-1")
    assert all(n.startswith("smt-alpha") for n in nets.split()), nets
    mounts = bed.bed("docker inspect -f '{{range .Mounts}}{{.Name}}{{.Source}} {{end}}' "
                     "smt-alpha-app-1 smt-alpha-worker-1 smt-alpha-orchestrator-1 "
                     "smt-alpha-postgres-1 smt-alpha-vaultd-1")
    assert "bravo" not in mounts and "selfmcp-bridge-sockets " not in mounts, mounts

    # ---- console shows both, with numbers
    page = con.page()
    assert "alpha" in page and "bravo" in page and "for the e2e" in page

    # ---- suspend / resume
    con.act("alpha", "suspend")
    r = c.get(f"https://alpha.{D}/healthz")
    assert r.status_code == 503 and "paused" in r.text
    con.act("alpha", "resume")
    assert c.get(f"https://alpha.{D}/healthz").status_code == 200
    again = mcp_call(c, f"https://alpha.{D}/mcp", testers["alpha"]["token"])
    assert again["overview_error"] is False

    # ---- delete bravo to the trash, then purge it
    r = con.act("bravo", "delete", confirm="bravo")
    assert r.status_code == 303, r.text[:400]
    vols = bed.bed("docker volume ls -q").split()
    assert not [v for v in vols if v.startswith("smt-bravo")], vols
    entry = bed.bed("ls /opt/selfmcp-cloud/trash").split()
    assert len(entry) == 1 and entry[0].startswith("bravo-")
    files = bed.bed(f"ls /opt/selfmcp-cloud/trash/{entry[0]}").split()
    assert "smt-bravo_pgdata.tar.gz" in files and "stack" in files, files
    try:  # no route any more (and no new certificate)
        gone = c.get(f"https://bravo.{D}/healthz").status_code
    except Exception as exc:
        gone = type(exc).__name__
    assert gone != 200, gone
    assert c.get(f"https://alpha.{D}/healthz").status_code == 200
    con.purge(entry[0])
    assert bed.bed("ls /opt/selfmcp-cloud/trash").split() == []
    report["testers"] = {k: v["mcp"] for k, v in testers.items()}
    print(json.dumps(report, indent=2))
