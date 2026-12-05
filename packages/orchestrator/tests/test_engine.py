"""Engine rules on FakeDocker: lock, budget, LRU, idle stop, backoff, egress, trash, installs."""

from __future__ import annotations

import asyncio
import base64
import json

import pytest

from selfmcp_orchestrator.engine import (
    BadRequest,
    BudgetExceeded,
    Conflict,
    EngineTooOld,
    Orchestrator,
    TooBusy,
)
from selfmcp_orchestrator.models import InstallSpec, RunSpec
from selfmcp_orchestrator.testing import FakeClock, FakeDocker, fake_orchestrator, fake_settings

ART = "ab" * 12


def spec(instance: str = "echo", **kw) -> RunSpec:
    base = {"instance": instance, "connector": "echo", "runtime": "python", "artifact": ART,
            "command": ["python", "-m", "echo"]}
    base.update(kw)
    return RunSpec.model_validate(base)


def service(instance: str, mb: int = 128, **kw) -> RunSpec:
    return spec(instance, mode="service", limits={"memory_mb": mb}, **kw)


async def orch(tmp_path=None, **settings) -> tuple[Orchestrator, FakeDocker, FakeClock]:
    d, c = FakeDocker(), FakeClock()
    if tmp_path is not None:
        settings.setdefault("firewall", "host")
        settings.setdefault("firewall_state_dir", str(tmp_path / "fw"))
        settings.setdefault("firewall_ack_timeout_s", 0)
    o = await fake_orchestrator(fake_settings(**settings), d, c)
    await d.volume_create(f"selfmcp-art-{ART}", {})
    return o, d, c


async def test_start_runs_and_second_start_refused():
    o, d, _ = await orch()
    st = await o.start(service("mail_a"))
    assert st.state == "running" and st.socket == "mail_a/bridge.sock" and st.app_token
    assert d.networks_["selfmcp-rn-mail_a"]["Internal"] is True
    with pytest.raises(Conflict, match="already running"):
        await o.start(service("mail_a"))
    assert sum(1 for c in d.containers_.values() if c.name == "selfmcp-run-mail_a") == 1


async def test_duplicate_start_refused_while_lock_held():
    o, d, _ = await orch()
    gate = asyncio.Event()
    real = d.create

    async def slow_create(name, body):
        if name.startswith("selfmcp-run-"):
            await gate.wait()
        return await real(name, body)

    d.create = slow_create  # type: ignore[method-assign]
    first = asyncio.create_task(o.start(service("tg")))
    await asyncio.sleep(0.01)
    with pytest.raises(Conflict, match="busy"):
        await o.start(service("tg"))
    gate.set()
    assert (await first).state == "running"


async def test_restart_is_stop_then_start_never_overlapping():
    o, d, _ = await orch()
    await o.start(service("tg"))
    d.calls.clear()
    await o.restart(service("tg"))
    names = [(k, v) for k, v in d.calls if k in ("stop", "create", "remove")
             and "helper" not in str(v)]
    assert names[0][0] == "stop" and ("create", "selfmcp-run-tg") in names
    assert names.index(("create", "selfmcp-run-tg")) > names.index(("remove", "selfmcp-run-tg"))


async def test_service_budget_refusal_names_the_numbers():
    o, _, _ = await orch()
    await o.start(service("mail_a", 128))
    await o.start(service("mail_b", 128))
    with pytest.raises(BudgetExceeded, match=r"300 MB: 256 MB in use, 128 MB requested"):
        await o.start(service("mail_c", 128))
    assert "mail_c" not in o.runners


async def test_on_demand_cap_evicts_least_recently_used():
    o, _, c = await orch()
    await o.ensure(spec("a"))
    c.advance(5)
    await o.ensure(spec("b"))
    c.advance(5)
    await o.touch("a")
    await o.ensure(spec("c"))
    assert {r.instance: r.state for r in o.list_runners()} == {
        "a": "running", "b": "stopped", "c": "running"}


async def test_service_not_evicted_by_on_demand():
    o, _, _ = await orch(on_demand_max=1)
    await o.start(service("svc"))
    await o.ensure(spec("a"))
    await o.ensure(spec("b"))
    assert o.status("svc").state == "running" and o.status("a").state == "stopped"


async def test_idle_stop():
    o, d, c = await orch()
    await o.ensure(spec("a", idle_stop_min=1))
    c.advance(59)
    await o.tick()
    assert o.status("a").state == "running"
    c.advance(2)
    await o.tick()
    assert o.status("a").state == "stopped"
    assert "selfmcp-rn-a" not in d.networks_


async def test_on_demand_crash_restarts_on_next_call():
    o, d, _ = await orch()
    st = await o.ensure(spec("a"))
    d.crash(st.container, 1)
    await o.tick()
    assert o.status("a").state == "stopped"
    assert (await o.ensure(spec("a"))).state == "running"


async def test_service_backoff_then_error():
    o, d, c = await orch()
    st = await o.start(service("svc"))
    waits = []
    for _ in range(4):
        d.crash(o.status("svc").container or st.container, 2, b"boom\n")
        await o.tick()
        r = o.runners["svc"]
        assert r.state == "backoff"
        waits.append(r.backoff_until - c.t)
        c.advance(waits[-1])
        await o.tick()
        assert o.status("svc").state == "running"
    assert waits == [1.0, 5.0, 30.0, 120.0]
    d.crash(o.status("svc").container, 2)
    await o.tick()
    st = o.status("svc")
    assert st.state == "error" and "crash loop" in (st.error or "")


async def test_backoff_resets_after_stable_run():
    o, d, c = await orch()
    await o.start(service("svc"))
    d.crash(o.status("svc").container, 1)
    await o.tick()
    c.advance(1)
    await o.tick()
    c.advance(601)
    await o.tick()
    assert o.runners["svc"].restarts == 0


async def test_allow_egress_proxy_policy_and_firewall(tmp_path):
    o, d, _ = await orch(tmp_path)
    s = spec("mail_w", mode="service", network={
        "egress": "allow", "cidrs": ["203.0.113.0/24"], "hosts": ["imap.example.com:993"]})
    await o.start(s)
    net = d.networks_["selfmcp-rn-mail_w"]
    sub = net["IPAM"]["Config"][0]["Subnet"]
    assert sub.startswith("10.214.") and net["Options"][
        "com.docker.network.bridge.enable_icc"] == "true"
    proxy = d._c("selfmcp-egress-proxy")
    assert proxy and proxy.running and "selfmcp-rn-mail_w" in proxy.networks
    policy = json.loads(d.files["selfmcp-egress-policy"]["policy.json"])
    assert policy["rules"] == [{"source": sub, "instance": "mail_w",
                                "hosts": ["imap.example.com:993"]}]
    fw = (tmp_path / "fw" / "mail_w.rules").read_text().splitlines()
    assert fw[1] == f"subnet {sub}" and fw[2].startswith("serial ")
    assert fw[3:] == ["accept 203.0.113.0/24"]
    assert net.get("Internal") is not True  # firewall=host: the DOCKER-USER rules filter
    env = dict(e.split("=", 1) for e in d._c("selfmcp-run-mail_w").body["Env"])
    assert env["HTTPS_PROXY"] == f"http://{proxy.networks['selfmcp-rn-mail_w']}:3128"
    await o.stop("mail_w")
    assert json.loads(d.files["selfmcp-egress-policy"]["policy.json"])["rules"] == []
    assert not (tmp_path / "fw" / "mail_w.rules").exists()
    assert "selfmcp-rn-mail_w" not in proxy.networks


async def test_allow_without_host_firewall_is_internal_and_refuses_cidrs():
    o, d, _ = await orch()  # firewall=none: Local mode, Docker Desktop, no host unit
    await o.ensure(spec("al", network={"egress": "allow", "hosts": ["imap.example.com"]}))
    net = d.networks_["selfmcp-rn-al"]
    assert net["Internal"] is True and net["IPAM"]["Config"][0]["Subnet"].startswith("10.214.")
    with pytest.raises(BadRequest, match="CIDR egress needs firewall=host"):
        await o.start(spec("cd", network={"egress": "allow", "cidrs": ["203.0.113.0/24"]}))
    assert "selfmcp-run-cd" not in {c.name for c in d.containers_.values()}
    seen = []
    real = d.network_create

    async def spy(body):
        seen.append(dict(body))
        return await real(body)

    d.network_create = spy  # type: ignore[method-assign]
    r = await o.install(InstallSpec(kind="npm", connector="gh", identifier="p", version="1"))
    assert (await o.wait_install(r.id, 5)).state == "done"
    assert [b.get("Internal") for b in seen if b["Name"].startswith("selfmcp-in-")] == [True]


async def test_host_firewall_ack_gates_start_and_covers_installs(tmp_path):
    import threading
    import time

    o, _, _ = await orch(tmp_path, firewall_ack_timeout_s=0.5)
    with pytest.raises(BadRequest, match="did not apply"):
        await o.start(spec("fw1", network={"egress": "allow", "hosts": ["example.com"]}))
    assert o.runners["fw1"].state == "error" and not (tmp_path / "fw" / "fw1.rules").exists()
    fwdir = tmp_path / "fw"
    seen: set[str] = set()
    stop = threading.Event()

    def host_unit():  # stands in for the path unit running `docker-user.rules apply`
        while not stop.is_set():
            for f in fwdir.glob("*.rules"):
                seen.add(f.stem)
                try:
                    text = f.read_text()
                except FileNotFoundError:  # removed between glob and read
                    continue
                serial = next(ln.split()[1] for ln in text.splitlines()
                              if ln.startswith("serial "))
                applied = fwdir / f"{f.stem}.applied"
                applied.write_text(serial + "\n")
                # the real unit applies a file atomically; a marker written after the
                # orchestrator removed the rules is not one it left behind (flake fix)
                if not f.exists():
                    applied.unlink(missing_ok=True)
            time.sleep(0.02)

    t = threading.Thread(target=host_unit, daemon=True)
    t.start()
    try:
        st = await o.start(spec("fw2", network={"egress": "allow", "hosts": ["example.com"]}))
        assert st.state == "running"
        r = await o.install(InstallSpec(kind="npm", connector="gh", identifier="p",
                                        version="1"))
        assert (await o.wait_install(r.id, 5)).state == "done"
    finally:
        stop.set()
        t.join()
    assert any(n.startswith("i_") for n in seen)  # the install network had its own file
    assert not list(fwdir.glob("i_*"))           # ... removed with the install


async def test_two_allow_runners_get_distinct_subnets():
    o, d, _ = await orch()
    for i in ("a", "b"):
        await o.ensure(spec(i, network={"egress": "allow", "hosts": ["example.com"]}))
    subs = {d.networks_[f"selfmcp-rn-{i}"]["IPAM"]["Config"][0]["Subnet"] for i in "ab"}
    assert len(subs) == 2


async def test_artifact_must_exist_and_oci_rules():
    o, _, _ = await orch()
    with pytest.raises(Conflict, match="not installed"):
        await o.start(spec("x", artifact="cd" * 12))
    img = "registry.test:5000/x@sha256:" + "0" * 64
    with pytest.raises(Conflict, match="not installed"):
        await o.start(spec("y", runtime="oci", artifact=None, image=img))
    await o.docker.image_pull(img)
    st = await o.start(spec("y", runtime="oci", artifact=None, image=img))
    assert o.docker._c(st.container).body["Image"] == img
    o.docker.images[img]["Config"]["Labels"] = {}
    await o.stop("y")
    with pytest.raises(BadRequest, match="runner base"):
        await o.start(spec("y", runtime="oci", artifact=None, image=img))
    with pytest.raises(BadRequest, match="allow-list"):
        await o.start(spec("z", runtime="oci", artifact=None,
                           image="docker.io/library/x@sha256:" + "0" * 64))


async def test_logs_are_scrubbed():
    o, d, _ = await orch()
    st = await o.start(service("svc", secret_env={"API_KEY": "planted-token-1234"}))
    d._c(st.container).logs = (b"key=planted-token-1234 b64="
                               + base64.b64encode(b"planted-token-1234") + b"\n")
    o.register_scrub("svc", ["answer-98765"], ttl_s=60)
    d._c(st.container).logs += b"code answer-98765\n"
    text = await o.logs("svc")
    assert "planted-token" not in text and "answer-98765" not in text
    assert "cGxhbnRlZC10b2tlbi0xMjM0" not in text


async def test_volume_created_once_and_survives_restart():
    o, d, _ = await orch()
    s = service("svc", volumes=[{"name": "cache", "path": "/var/lib/connector"}])
    await o.start(s)
    d.files["selfmcp-conn-svc-cache"] = {"state.json": b"{}"}
    await o.restart(s)
    assert d.files["selfmcp-conn-svc-cache"] == {"state.json": b"{}"}


async def test_remove_copies_to_trash_then_removes():
    o, d, _ = await orch()
    s = service("svc", volumes=[{"name": "cache", "path": "/var/lib/connector"}])
    await o.start(s)
    d.files["selfmcp-conn-svc-cache"] = {"a.txt": b"hello"}
    res = await o.remove("svc")
    v = res.volumes[0]
    assert v["verified"] and v["removed"] and v["trash"].startswith("trash/")
    assert "selfmcp-conn-svc-cache" not in d.volumes_
    assert d.files["selfmcp_data"][f"{v['trash']}/a.txt"] == b"hello"
    assert "svc" not in o.runners
    order = [k for k, val in d.calls if k in ("helper", "volume_remove")]
    assert order[-2:] == ["helper", "volume_remove"]


async def test_remove_keeps_volume_when_verify_fails():
    o, d, _ = await orch()
    await o.start(service("svc", volumes=[{"name": "cache", "path": "/var/lib/connector"}]))
    d.fail_verify = True
    res = await o.remove("svc")
    assert res.volumes[0]["removed"] is False
    assert "selfmcp-conn-svc-cache" in d.volumes_


async def test_remove_without_trash_refuses():
    o, d, _ = await orch(trash_volume="")
    await o.start(service("svc", volumes=[{"name": "cache", "path": "/var/lib/connector"}]))
    with pytest.raises(Conflict, match="trash"):
        await o.remove("svc")
    assert "selfmcp-conn-svc-cache" in d.volumes_


async def test_legacy_engine_refused_unless_allowed():
    d = FakeDocker(api=(1, 43))
    o = Orchestrator(fake_settings(), d)  # type: ignore[arg-type]
    with pytest.raises(EngineTooOld):
        await o.startup(ticker=False)
    o = await fake_orchestrator(fake_settings(allow_legacy_engine=True), FakeDocker(api=(1, 43)))
    await o.docker.volume_create(f"selfmcp-art-{ART}", {})
    await o.start(spec("a"))
    vol = o.docker.volumes_["selfmcp-bridge-a"]
    assert vol["Options"]["device"].endswith("/selfmcp-bridge-sockets/_data/a")


async def test_adopt_after_restart():
    o, d, _ = await orch()
    await o.start(service("svc"))
    o2 = Orchestrator(o.s, d, clock=FakeClock())  # type: ignore[arg-type]
    await o2.startup(ticker=False)
    st = o2.status("svc")
    assert st.state == "running" and st.app_token == o.status("svc").app_token
    d.crash(st.container, 1)
    await o2.tick()
    assert o2.status("svc").state == "needs_start"


async def test_adopted_runner_logs_scrubbed_or_withheld():
    o, d, _ = await orch()
    st = await o.start(service("svc", secret_env={"API_KEY": "planted-secret-7731"}))
    cid = st.container
    d.containers_[cid].logs = (f"key=planted-secret-7731 tok={st.app_token} "
                               "answer=otp-998877\n").encode()
    labels = d.containers_[cid].body["Labels"]
    assert labels["selfmcp.secret_env_keys"] == "API_KEY"
    assert "planted-secret-7731" not in json.dumps(labels)
    o2 = Orchestrator(o.s, d, clock=FakeClock())  # type: ignore[arg-type]
    await o2.startup(ticker=False)
    with pytest.raises(Conflict, match="withheld"):
        await o2.logs("svc")
    o2.register_scrub("svc", ["otp-998877"], 60)  # the app re-registers its TTL answers
    text = await o2.logs("svc")
    for v in ("planted-secret-7731", st.app_token, "otp-998877"):
        assert v not in text
    assert text.count("[REDACTED]") == 3


async def test_tick_rechecks_under_lock_and_never_undoes_a_restart():
    o, d, c = await orch()
    s = spec("od", idle_stop_min=1)
    await o.ensure(s)
    c.advance(61)
    real = d.inspect
    raced = asyncio.Event()

    async def slow_inspect(cid):
        info = await real(cid)
        if not raced.is_set():
            raced.set()
            await o.ensure(s)  # a call lands between tick's decision and its lock
        return info

    d.inspect = slow_inspect  # type: ignore[method-assign]
    await o.tick()
    assert o.status("od").state == "running"  # freshly used: not idle-stopped


async def test_quota_sampling_runs_in_background():
    o, d, c = await orch(quota_every_s=1)
    await o.start(service("q", volumes=[{"name": "data", "path": "/var/lib/q", "size_mb": 1}]))
    gate = asyncio.Event()
    real = o.volume_usage

    async def stuck(instance, name):
        await gate.wait()
        return await real(instance, name)

    o.volume_usage = stuck  # type: ignore[method-assign]
    c.advance(5)
    await asyncio.wait_for(o.tick(), 1)  # returns although the sample hangs
    d.crash(o.status("q").container, 1)
    await asyncio.wait_for(o.tick(), 1)  # crash handling is not blocked either
    assert o.status("q").state == "backoff"
    gate.set()
    await o.shutdown()


# ------------------------------------------------------------------ installs
async def test_install_artifact_flow():
    o, d, _ = await orch()
    r = await o.install(InstallSpec(kind="npm", connector="gh", identifier="pkg", version="1.0.0"))
    res = await o.wait_install(r.id, 5)
    assert res.state == "done" and res.pin.startswith("npm:") and res.artifact
    assert f"selfmcp-art-{res.artifact}" in d.volumes_
    assert not [n for n in d.networks_ if n.startswith("selfmcp-in-")]
    assert json.loads(d.files["selfmcp-egress-policy"]["policy.json"])["rules"] == []


async def test_install_failure_removes_build_output():
    o, d, _ = await orch()
    d.install_result = lambda spec: (1, {"ok": False, "error": "npm ci failed"})
    r = await o.install(InstallSpec(kind="npm", connector="gh", identifier="pkg", version="1"))
    res = await o.wait_install(r.id, 5)
    assert res.state == "error" and "npm ci failed" in res.error
    assert not [v for v in d.volumes_ if v.startswith("selfmcp-art-") and ART not in v]


async def test_install_queue_and_host_allow_list():
    o, d, _ = await orch()
    gate = asyncio.Event()
    real = d.run_to_end

    async def slow(name, body, timeout_s, *, archive=None):
        if name.startswith("selfmcp-install-"):
            await gate.wait()
        return await real(name, body, timeout_s, archive=archive)

    d.run_to_end = slow  # type: ignore[method-assign]
    sp = InstallSpec(kind="pypi", connector="x", identifier="p", version="1")
    for _ in range(3):
        await o.install(sp)
    with pytest.raises(TooBusy):
        await o.install(sp)
    gate.set()
    with pytest.raises(BadRequest, match="allow-list"):
        await o.install(InstallSpec(kind="npm", connector="x", identifier="p", version="1",
                                    hosts=("evil.example.net",)))


async def test_oci_registry_allow_list_and_digest_pin():
    o, _d, _ = await orch()
    with pytest.raises(BadRequest, match="allow-list"):
        await o.install(InstallSpec(kind="oci", connector="x", image="docker.io/library/x:1"))
    r = await o.install(InstallSpec(kind="oci", connector="x",
                                    image="registry.test:5000/tools/echo:1.0"))
    res = await o.wait_install(r.id, 5)
    assert res.state == "done" and res.image.startswith("registry.test:5000/tools/echo@sha256:")


def test_firewall_script_renders_rules(tmp_path):
    import subprocess
    from pathlib import Path

    from selfmcp_orchestrator.egress import FirewallFiles

    fw = FirewallFiles(str(tmp_path), enabled=True)
    fw.write("mail_w", "10.214.0.16/28", ["203.0.113.0/24", "2001:db8::/32"])
    fw.write("tg", "10.214.0.32/28", [])
    script = Path(__file__).resolve().parents[3] / "deploy" / "docker-user.rules"
    r = subprocess.run(["sh", str(script), "apply", str(tmp_path)], capture_output=True,
                       text=True, env={"DRY_RUN": "1", "PATH": "/usr/bin:/bin"}, check=True)
    lines = [ln.removeprefix("iptables -w ") for ln in r.stdout.splitlines()]
    assert "-A SELFMCP-ALLOW -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN" in lines
    # traffic to the host itself goes through INPUT, never DOCKER-USER: both pools dropped
    assert "-A SELFMCP-INPUT -s 10.214.0.0/16 -j DROP" in lines
    assert "-A SELFMCP-INPUT -s 10.213.0.0/16 -j DROP" in lines
    assert "-C INPUT -j SELFMCP-INPUT" in lines
    assert "-A SELFMCP-ALLOW -s 10.214.0.0/16 -p udp --dport 53 -j DROP" in lines
    assert "-A SELFMCP-ALLOW -s 10.214.0.16/28 -d 10.214.0.16/28 -j RETURN" in lines
    assert "-A SELFMCP-ALLOW -s 10.214.0.16/28 -d 203.0.113.0/24 -j RETURN" in lines
    assert not any("2001:db8" in ln for ln in lines) and "IPv6" in r.stderr
    assert not any("10.214.0.32/28 -d 203" in ln for ln in lines)
    drop = lines.index("-A SELFMCP-ALLOW -s 10.214.0.0/16 -j DROP")
    assert drop > max(i for i, ln in enumerate(lines) if "-j RETURN" in ln)
    assert "-C DOCKER-USER -j SELFMCP-ALLOW" in lines  # dry run: the check "succeeds"
    acks = [ln for ln in lines if ln.startswith("ack ")]
    assert len(acks) == 2 and lines.index(acks[0]) > lines.index("-C DOCKER-USER -j SELFMCP-ALLOW")


async def test_config_files_and_data_folder(tmp_path):
    """ADR 0100: files reach the bridge as private env, never a label; HOME is the data
    volume; clearing it copies to the trash first and keeps the runner's other volumes."""
    from selfmcp_core.connectors import runconf as RC
    from selfmcp_orchestrator.mapping import run_spec

    secret = "-".join(["pw", "Gq83nVz1xKe5mTr0"])
    conf = RC.RunConf(args=("--config", "/config/a.json"), env={"LEVEL": "debug"},
                      files=(RC.RunFile(path="/config/a.json", secret=True,
                                        slot="file_a_json"),))
    s = run_spec({"id": "mail", "source": {"kind": "npm"}, "entrypoint": {"args": ["x"]}},
                 instance="mail", artifact=ART, launcher="mail-mcp",
                 secrets={"file_a_json": f'{{"password": "{secret}"}}'}, run=conf)
    assert list(s.command) == ["mail-mcp", "--config", "/config/a.json"]
    assert s.home == RC.DATA_DIR and secret not in repr(s)
    o, d, _ = await orch()
    await o.start(s)
    body = next(c.body for c in d.containers_.values() if c.name == "selfmcp-run-mail")
    env = dict(e.split("=", 1) for e in body["Env"])
    f0 = json.loads(env["SELFMCP_BRIDGE_FILE_0"])
    assert f0["p"] == "/config/a.json" and secret in base64.b64decode(f0["b"]).decode()
    assert env["HOME"] == RC.DATA_DIR and env["LEVEL"] == "debug"
    assert "gid=10001" in body["HostConfig"]["Tmpfs"]["/config"]
    assert secret not in json.dumps(body["Labels"])
    d.files["selfmcp-conn-mail-mcpdata"] = {"session": b"s"}
    assert await o.volume_usage("mail", RC.DATA_VOLUME) == 1
    res = await o.clear_volume("mail", RC.DATA_VOLUME)
    assert res["verified"] and res["removed"] and "mail" in o.runners
    assert "selfmcp-conn-mail-mcpdata" not in d.volumes_
    assert d.files["selfmcp_data"][f"{res['trash']}/session"] == b"s"
    with pytest.raises(ValueError, match="/config/"):
        RunSpec.model_validate({**s.model_dump(), "files": [
            {"path": "/etc/passwd", "content_b64": ""}]})
