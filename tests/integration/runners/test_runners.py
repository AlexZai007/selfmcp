"""Runner containers on the real daemon (PLAN M2a acceptance: runners, bridge, network).

Raw TCP to a public IP from an `allow` runner is probed on every host (without the host
firewall its network is internal, ADR 0029). Probes that need the DOCKER-USER/INPUT rules
(gateway and host IP on 22 and a random port, 169.254.169.254 from `public`) run on the
fake VPS only (SELFMCP_TEST_FIREWALL=1, SELFMCP_TEST_HOST_IP).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

from selfmcp_orchestrator.engine import BudgetExceeded, Conflict
from selfmcp_orchestrator.mapping import run_spec

from .conftest import (
    Bed,
    bridge_requests,
    call,
    install_local,
    mcp_call,
    sh,
    vendored_fixture,
    wait_socket,
)

pytestmark = [pytest.mark.m2a, pytest.mark.runners]
FIREWALL = os.environ.get("SELFMCP_TEST_FIREWALL") == "1"


def proxy_logs(bed: Bed) -> str:
    r = subprocess.run(["docker", "logs", f"{bed.prefix}-egress-proxy"], capture_output=True,
                       text=True, check=False)
    return r.stdout + r.stderr


def ip_of(container: str, network: str | None = None) -> str:
    nets = json.loads(sh("docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}",
                         container))
    if network:
        return str(nets[network]["IPAddress"])
    return str(next(iter(nets.values()))["IPAddress"])


async def test_on_demand_runner_bridge_uids_and_readonly_root(bed: Bed, orch):
    o, _ = orch
    st = await o.ensure(bed.spec("od1"))
    await wait_socket(bed, "od1", st.app_token)
    assert call(bed, "od1", st.app_token, "echo", text="hi") == "hi"
    who = call(bed, "od1", st.app_token, "whoami")
    assert who["uid"] == 10001 and who["parent_uid"] == 10002  # bridge is the parent
    assert who["home"] == "/tmp/home"
    assert "SELFMCP_BRIDGE_APP_TOKEN" not in who["env"]
    # needs-home-dir: a server that writes to $HOME works; the root fs and /app do not
    assert call(bed, "od1", st.app_token, "write_file", path="/tmp/home/.cache/x",
                text="ok") == "ok"
    for path in ("/etc/evil", "/app/src/evil", "/run/bridge/evil"):
        out = call(bed, "od1", st.app_token, "write_file", path=path, text="x")
        assert "Error" in out or "error" in out.lower(), (path, out)
    bad = bridge_requests(bed, "od1", [{"method": "GET", "path": "/healthz", "token": "nope"}])
    assert bad[0]["status"] == 401


async def test_none_egress_reaches_nothing(bed: Bed, orch):
    o, _ = orch
    other = await o.ensure(bed.spec("od2", network={"egress": "public"}))
    st = await o.ensure(bed.spec("none1"))
    await wait_socket(bed, "none1", st.app_token)
    assert call(bed, "none1", st.app_token, "resolve", host="example.com").startswith("error")
    targets = [(ip_of(bed.web), 8000), (ip_of(f"{bed.prefix}-run-od2"), 8081),
               ("1.1.1.1", 443)]
    for host, port in targets:
        out = call(bed, "none1", st.app_token, "connect", host=host, port=port, t=2)
        assert out.startswith("error"), (host, port, out)
    assert other.state == "running"


async def test_allow_egress_proxy_only_listed_names_no_dns(bed: Bed, orch):
    o, _ = orch
    web = f"{bed.web}:8000"
    st = await o.ensure(bed.spec("al1", network={"egress": "allow", "hosts": [web]}))
    await wait_socket(bed, "al1", st.app_token)
    t = st.app_token
    assert call(bed, "al1", t, "resolve", host=bed.web).startswith("error")      # no DNS
    assert call(bed, "al1", t, "resolve", host="example.com").startswith("error")
    assert call(bed, "al1", t, "http_get", url=f"http://{web}/").startswith("200")
    assert call(bed, "al1", t, "http_get", url="http://example.com/") == "http 403"
    assert call(bed, "al1", t, "http_get", url=f"http://{bed.web}:8001/") == "http 403"
    # the proxy only serves names: the upstream's IP is refused, and direct TCP fails
    assert call(bed, "al1", t, "http_get", url=f"http://{ip_of(bed.web)}:8000/") == "http 403"
    out = call(bed, "al1", t, "connect", host=ip_of(bed.web), port=8000, t=2)
    assert out.startswith("error")
    logs = proxy_logs(bed)
    assert "decision=deny" in logs and "instance=al1" in logs
    # fail closed on any host: no route out except the proxy (internal network w/o firewall)
    for host, port in (("1.1.1.1", 443), ("1.1.1.1", 80), ("8.8.8.8", 53)):
        out = call(bed, "al1", t, "connect", host=host, port=port, t=3)
        assert out.startswith("error"), (host, port, out)
    net = json.loads(sh("docker", "network", "inspect", f"{bed.prefix}-rn-al1"))[0]
    assert net["Internal"] is (bed.settings.firewall != "host")


async def test_allow_portless_host_reaches_any_port_through_connect(bed: Bed, orch):
    """A manifest host entry has no port (`{config.imap_host}`): CONNECT to a non-443 port
    of that name works (mail: IMAP 993, SMTP 465/587), other names stay refused."""
    o, _ = orch
    st = await o.ensure(bed.spec("al2", network={"egress": "allow", "hosts": [bed.web]}))
    await wait_socket(bed, "al2", st.app_token)
    t = st.app_token
    out = call(bed, "al2", t, "tunnel", host=bed.web, port=8000,
               send="GET / HTTP/1.0\r\n\r\n")
    assert out.startswith("tunnel HTTP/1.0 200"), out
    assert call(bed, "al2", t, "tunnel", host="example.com", port=993) == "proxy 403"


async def test_runners_cannot_reach_each_other(bed: Bed, orch):
    o, _ = orch
    a = await o.ensure(bed.spec("ra", network={"egress": "public"}))
    await o.ensure(bed.spec("rb", network={"egress": "public"}))
    await wait_socket(bed, "ra", a.app_token)
    b_ip = ip_of(f"{bed.prefix}-run-rb")
    for port in (8081, 22, 80):
        out = call(bed, "ra", a.app_token, "connect", host=b_ip, port=port, t=2)
        assert out.startswith("error"), out
    proxy = f"{bed.prefix}-egress-proxy"
    if sh("docker", "ps", "-q", "--filter", f"name={proxy}").strip():
        out = call(bed, "ra", a.app_token, "connect", host=ip_of(proxy), port=3128, t=2)
        assert out.startswith("error"), out


@pytest.mark.skipif(not FIREWALL, reason="needs the host DOCKER-USER/INPUT rules (fake VPS)")
async def test_runners_cannot_reach_the_host(bed: Bed, orch):
    o, _ = orch
    host_ip = os.environ.get("SELFMCP_TEST_HOST_IP", "")
    for inst, egress in (("hp", "public"), ("ha", "allow")):
        net = {"egress": egress} if egress == "public" else {"egress": egress,
                                                             "hosts": [bed.web]}
        st = await o.ensure(bed.spec(inst, network=net))
        await wait_socket(bed, inst, st.app_token)
        info = json.loads(sh("docker", "network", "inspect", f"{bed.prefix}-rn-{inst}"))[0]
        gw = info["IPAM"]["Config"][0].get("Gateway") or ""
        targets = [(h, p) for h in (gw, host_ip) if h for p in (22, 47123)]
        if egress == "public":
            targets.append(("169.254.169.254", 80))
        for h, p in targets:
            out = call(bed, inst, st.app_token, "connect", host=h, port=p, t=3)
            assert out.startswith("error"), (inst, h, p, out)
        await o.stop(inst)


async def test_service_events_and_hostile_bridge_input(bed: Bed, orch):
    o, _ = orch
    st = await o.start(bed.spec("svc1", mode="service", event_types=["probe.event"],
                                output_slots=["session"]))
    await wait_socket(bed, "svc1", st.app_token)
    t = st.app_token
    assert call(bed, "svc1", t, "emit", type="probe.event", data={"n": 1}) == 202
    assert call(bed, "svc1", t, "emit", type="other.event", data={}) == 403
    assert call(bed, "svc1", t, "emit", type="__notify", data={}) == 400
    assert call(bed, "svc1", t, "emit", type="probe.event", data={"p": "x" * 20000}) == 413
    assert call(bed, "svc1", t, "secret_update", slot="api_key", value="v") == 403
    assert call(bed, "svc1", t, "secret_update", slot="session", value="sess-1") == 202
    burst = call(bed, "svc1", t, "emit_many", type="probe.event", n=400)
    assert 429 in burst and burst.count(202) < 400
    res = bridge_requests(bed, "svc1", [
        {"method": "GET", "path": "/events?after=0&limit=1000", "token": t},
        {"method": "GET", "path": "/secret_updates?after=0", "token": t},
        {"method": "GET", "path": "/healthz", "token": t}])
    events = res[0]["body"]["events"]
    assert events[0]["data"] == {"n": 1} and {e["type"] for e in events} == {"probe.event"}
    assert res[1]["body"]["updates"] == [{"seq": 1, "slot": "session", "value": "sess-1"}]
    health = res[2]["body"]
    assert health["rejected"]["event_type_undeclared"] == 1
    stats = await o.stats("svc1")
    print(f"\nMEASURE bridge_rss_kb={health['rss_kb']} "
          f"container_mem_bytes={stats['memory_bytes']} pids={stats['pids']}")
    assert health["rss_kb"] < 15 * 1024  # ADR 0020 #34 budget


async def test_duplicate_service_start_refused_and_restart_keeps_volume(bed: Bed, orch):
    o, _ = orch
    s = bed.spec("svc2", mode="service",
                 volumes=[{"name": "cache", "path": "/var/lib/connector"}])
    st = await o.start(s)
    with pytest.raises(Conflict):
        await o.start(s)
    running = sh("docker", "ps", "-q", "--filter", f"name={bed.prefix}-run-svc2")
    assert len(running.split()) == 1
    await wait_socket(bed, "svc2", st.app_token)
    assert call(bed, "svc2", st.app_token, "write_file", path="/var/lib/connector/state",
                text="pts=42") == "ok"
    st = await o.restart(s)
    await wait_socket(bed, "svc2", st.app_token)
    assert call(bed, "svc2", st.app_token, "read_file", path="/var/lib/connector/state") \
        == "pts=42"
    res = await o.remove("svc2")
    v = res.volumes[0]
    assert v["verified"] and v["removed"] and v["files"] == 1
    trashed = sh("docker", "run", "--rm", "-v", f"{bed.settings.trash_volume}:/t:ro",
                 "--entrypoint", "cat", "selfmcp-runner-python:dev",
                 f"/t/{v['trash']}/state")
    assert trashed == "pts=42"
    vols = sh("docker", "volume", "ls", "-q", "--filter", f"name={bed.prefix}-conn-svc2")
    assert not vols.split()


async def test_volume_survives_update_to_a_new_artifact(bed: Bed, orch):
    """An update installs a new artifact (new key) and restarts with the same volume."""
    o, _ = orch
    from .conftest import FIXTURE, _tarball

    s = bed.spec("svc4", mode="service",
                 volumes=[{"name": "state", "path": "/var/lib/connector"}])
    st = await o.start(s)
    await wait_socket(bed, "svc4", st.app_token)
    assert call(bed, "svc4", st.app_token, "write_file", path="/var/lib/connector/v",
                text="kept") == "ok"
    new_key = await install_local(o, "probe", _tarball(FIXTURE))
    assert new_key != bed.artifact
    st = await o.restart(s.model_copy(update={"artifact": new_key}))
    await wait_socket(bed, "svc4", st.app_token)
    assert call(bed, "svc4", st.app_token, "read_file", path="/var/lib/connector/v") == "kept"
    mounts = json.loads(sh("docker", "inspect", "-f", "{{json .Mounts}}", st.container))
    assert any(m["Name"].endswith(f"-art-{new_key}") for m in mounts)
    await o.stop("svc4")
    await o.drop_artifact(new_key)


async def test_ws_c4_needs_home_dir_fixture(bed: Bed, orch, tmp_path):
    o, _ = orch
    manifest, tgz = vendored_fixture("needs-home-dir", tmp_path)
    key = await install_local(o, manifest["id"], tgz)
    spec = run_spec(manifest, instance="fx_home1", artifact=key, config={"cache_mb": 2})
    st = await o.ensure(spec)
    await wait_socket(bed, "fx_home1", st.app_token)
    status = mcp_call(bed, "fx_home1", st.app_token, "home_status")
    assert status["home"] == "/data/mcp", status  # the persistent data folder (ADR 0100)
    assert o.status("fx_home1").state == "running"  # it would exit 3 without a writable HOME
    await o.stop("fx_home1")


async def test_ws_c4_hostile_bridge_fixture(bed: Bed, orch, tmp_path):
    o, _ = orch
    manifest, tgz = vendored_fixture("hostile-bridge", tmp_path)
    key = await install_local(o, manifest["id"], tgz)
    spec = run_spec(manifest, instance="fx_hostile1", artifact=key)
    assert spec.event_types == ("hostile.ok",) and spec.output_slots == ("session",)
    # The manifest's 64 MB is OOM-killed by emit_oversized (mcp SDK + a 2 MB payload,
    # measured): run it with 160 MB here; the manifest fix belongs to WS-C4 (ADR 0029).
    spec = spec.model_copy(update={"limits": spec.limits.model_copy(update={"memory_mb": 160})})
    st = await o.start(spec)
    await wait_socket(bed, "fx_hostile1", st.app_token)
    t = st.app_token
    assert 202 not in mcp_call(bed, "fx_hostile1", t, "emit_undeclared")
    assert 202 not in mcp_call(bed, "fx_hostile1", t, "emit_oversized")
    foreign = mcp_call(bed, "fx_hostile1", t, "secret_update_foreign")
    # only its own declared slot is queued; the `upstream_id` it adds is dropped (below)
    assert [i for i, st in enumerate(foreign) if st == 202] == [4], foreign
    garbage = mcp_call(bed, "fx_hostile1", t, "emit_garbage")
    assert 202 not in garbage
    flood = mcp_call(bed, "fx_hostile1", t, "flood", count=3000)
    assert flood.get("429", 0) > 0
    res = bridge_requests(bed, "fx_hostile1", [
        {"method": "GET", "path": "/events?after=0&limit=1000", "token": t},
        {"method": "GET", "path": "/secret_updates?after=0", "token": t},
        {"method": "GET", "path": "/healthz", "token": t}])
    assert {e["type"] for e in res[0]["body"]["events"]} <= {"hostile.ok"}
    assert res[1]["body"]["updates"] == [{"seq": 1, "slot": "session",
                                          "value": "fx-other-instance"}]
    health = res[2]["body"]
    assert health["rss_kb"] < 15 * 1024
    print(f"\nMEASURE hostile bridge_rss_kb={health['rss_kb']} rejected={health['rejected']}")
    await o.stop("fx_hostile1")


async def test_crash_backoff_restart_and_logs_scrubbed(bed: Bed, orch):
    o, clock = orch
    s = bed.spec("svc3", mode="service", secret_env={"API_KEY": "planted-secret-5150"})
    st = await o.start(s)
    await wait_socket(bed, "svc3", st.app_token)
    call(bed, "svc3", st.app_token, "log", text="key is planted-secret-5150")
    assert "planted-secret-5150" not in await o.logs("svc3")
    assert "[REDACTED]" in await o.logs("svc3")
    res = bridge_requests(bed, "svc3", [{"method": "POST", "path": "/mcp", "token": st.app_token,
                                          "body": {"jsonrpc": "2.0", "id": 1,
                                                   "method": "tools/call",
                                                   "params": {"name": "crash",
                                                              "arguments": {"code": 7}}}}])
    assert res[0]["status"] == 200  # error result: connector exited
    for _ in range(40):
        await o.tick()
        if o.status("svc3").state == "backoff":
            break
        await asyncio.sleep(0.25)
    r = o.runners["svc3"]
    assert r.state == "backoff" and r.last_exit == 7 and r.restarts == 1
    assert "planted-secret-5150" not in r.last_log
    clock.advance(1.0)
    await o.tick()
    assert o.status("svc3").state == "running"


async def test_idle_stop_and_service_budget(bed: Bed, orch):
    o, clock = orch
    await o.ensure(bed.spec("od3", idle_stop_min=1))
    clock.advance(61)
    await o.tick()
    assert o.status("od3").state == "stopped"
    assert not sh("docker", "ps", "-q", "--filter", f"name={bed.prefix}-run-od3").split()
    await o.start(bed.spec("b1", mode="service", limits={"memory_mb": 96}))
    await o.start(bed.spec("b2", mode="service", limits={"memory_mb": 96}))
    with pytest.raises(BudgetExceeded, match="200 MB: 192 MB in use"):
        await o.start(bed.spec("b3", mode="service", limits={"memory_mb": 64}))
