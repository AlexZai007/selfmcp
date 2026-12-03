"""Spec validation and container bodies: the fixed security options (ARCH §4.8)."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from selfmcp_orchestrator import bodies as B
from selfmcp_orchestrator.egress import ProxyRule, allocate, host_allowed, policy_json
from selfmcp_orchestrator.models import InstallSpec, Network, RunSpec, VolumeSpec
from selfmcp_orchestrator.scrub import MASK, ValueScrubber
from selfmcp_orchestrator.testing import FakeClock, fake_settings

ART = "ab" * 12


def spec(**kw) -> RunSpec:
    base = {"instance": "echo", "connector": "echo", "runtime": "python", "artifact": ART,
            "command": ["python", "-m", "echo"]}
    base.update(kw)
    return RunSpec.model_validate(base)


@pytest.mark.parametrize("kw", [
    {"instance": "Echo"}, {"instance": "1x"}, {"instance": "a" * 33},
    {"env": {"HOME": "/x"}}, {"env": {"SELFMCP_BRIDGE_TOKEN": "x"}}, {"env": {"LD_PRELOAD": "x"}},
    {"env": {"A": "x"}, "secret_env": {"A": "y"}},
    {"volumes": [{"name": "c", "path": "/etc"}]},
    {"volumes": [{"name": "c", "path": "/var/lib/../etc"}]},
    {"volumes": [{"name": "c", "path": "/run/bridge"}]},
    {"network": {"egress": "allow", "cidrs": ["10.0.0.0/8"]}},
    {"network": {"egress": "allow", "cidrs": ["169.254.169.254/32"]}},
    {"network": {"egress": "allow", "cidrs": ["100.64.1.0/24"]}},
    {"network": {"egress": "allow", "hosts": ["203.0.113.5"]}},
    {"network": {"egress": "none", "hosts": ["example.com"]}},
    {"event_types": ["message.received"]},          # on_demand cannot emit
    {"runtime": "oci", "artifact": None, "image": "registry.test:5000/x:latest"},
    {"limits": {"memory_mb": 99999}}, {"tmpfs_mb": 512},
    {"privileged": True}, {"cap_add": ["NET_ADMIN"]},   # unknown keys are rejected
])
def test_bad_specs_rejected(kw):
    with pytest.raises(ValidationError):
        spec(**kw)


def test_good_spec_and_secret_not_in_repr():
    s = spec(secret_env={"API_KEY": "planted-secret-value"},
             network={"egress": "allow", "cidrs": ["203.0.113.0/24"],
                      "hosts": ["imap.example.com:993", "*.example.org"]},
             volumes=[{"name": "cache", "path": "/var/lib/connector"}])
    assert "planted-secret-value" not in repr(s)
    assert s.network.hosts == ("imap.example.com:993", "*.example.org")


def test_install_spec_rules():
    with pytest.raises(ValidationError):
        InstallSpec(kind="git", connector="x", url="https://git.example.com/a.git",
                    commit="main", build="python")
    with pytest.raises(ValidationError):
        InstallSpec(kind="npm", connector="x", identifier="pkg")
    with pytest.raises(ValidationError):
        InstallSpec(kind="npm", connector="x", identifier="p", version="1",
                    files={"../evil": "x"})
    InstallSpec(kind="git", connector="x", url="https://git.example.com/a.git",
                commit="a" * 40, build="python")


def test_run_body_security_options():
    s = fake_settings()
    sp = spec(secret_env={"API_KEY": "planted-secret-value"}, tmpfs_mb=32,
              volumes=[VolumeSpec(name="cache", path="/var/lib/connector")])
    body = B.run_body(s, sp, image="img", network="net", subpath=True, app_token="at",
                      connector_token="ct", proxy_ip=None)
    h = body["HostConfig"]
    assert h["CapDrop"] == ["ALL"] and h["CapAdd"] == ["SETUID", "SETGID"]
    assert h["ReadonlyRootfs"] is True and "Privileged" not in h
    assert h["SecurityOpt"] == ["no-new-privileges:true"]
    assert h["Memory"] == h["MemorySwap"] == 160 * 1024 * 1024
    assert h["PidsLimit"] == 128 and h["Init"] is True
    assert h["Dns"] == [s.unreachable_dns]
    assert "uid=10001" in h["Tmpfs"]["/tmp/home"] and "size=32m" in h["Tmpfs"]["/tmp"]
    assert not any(k in h for k in ("Binds", "Devices", "PidMode", "IpcMode", "UsernsMode"))
    mounts = {m["Target"]: m for m in h["Mounts"]}
    assert mounts["/run/bridge"]["VolumeOptions"] == {"Subpath": "echo", "NoCopy": True}
    assert mounts["/app"]["ReadOnly"] is True
    assert mounts["/var/lib/connector"]["Source"] == "selfmcp-conn-echo-cache"
    env = dict(e.split("=", 1) for e in body["Env"])
    assert env["HOME"] == "/tmp/home" and env["API_KEY"] == "planted-secret-value"
    assert "planted-secret-value" not in json.dumps(body["Labels"])
    assert body["Entrypoint"] == ["selfmcp-bridge", "--"]


def test_public_has_dns_allow_has_proxy():
    s = fake_settings()
    pub = B.run_body(s, spec(network={"egress": "public"}), image="i", network="n",
                     subpath=False, app_token="a", connector_token="c", proxy_ip=None)
    assert "Dns" not in pub["HostConfig"]
    assert pub["HostConfig"]["Mounts"][0]["Source"] == "selfmcp-bridge-echo"
    allow = B.run_body(s, spec(network={"egress": "allow", "hosts": ["example.com"]}),
                       image="i", network="n", subpath=True, app_token="a",
                       connector_token="c", proxy_ip="10.214.0.3")
    env = dict(e.split("=", 1) for e in allow["Env"])
    assert env["HTTPS_PROXY"] == "http://10.214.0.3:3128" and env["NODE_USE_ENV_PROXY"] == "1"


def test_install_and_helper_bodies():
    s = fake_settings()
    b = B.install_body(s, image="i", artifact=ART, network="n", proxy_ip="10.214.0.2",
                       install_id="i_1", connector="c")
    assert b["User"] == "10001:10001" and b["HostConfig"]["CapDrop"] == ["ALL"]
    assert "CapAdd" not in b["HostConfig"]
    assert b["HostConfig"]["Memory"] == 512 * 1024 * 1024
    h = B.helper_body(s, ["usage", "/v"], [])
    assert h["HostConfig"]["NetworkMode"] == "none"


def test_allocate_and_hosts():
    assert allocate("10.214.0.0/16", 28, ["10.214.0.0/28", "10.214.0.32/27"]) == "10.214.0.16/28"
    assert host_allowed(["*.example.org"], "a.example.org")
    assert not host_allowed(["*.example.org"], "a.b.example.org")
    assert not host_allowed(["*.example.org"], "example.org")
    assert host_allowed(["verdaccio:4873"], "verdaccio:4873")
    assert not host_allowed(["verdaccio:4873"], "verdaccio")
    text = policy_json([ProxyRule("10.214.0.16/28", "m", ("imap.example.com:993",))], [])
    assert json.loads(text)["rules"][0]["hosts"] == ["imap.example.com:993"]


def test_allocate_exhausted():
    from selfmcp_orchestrator.egress import PoolExhausted

    with pytest.raises(PoolExhausted):
        allocate("10.214.0.0/27", 28, ["10.214.0.0/28", "10.214.0.16/28"])


def test_scrubber_encodings_and_ttl():
    clock = FakeClock()
    sc = ValueScrubber(clock)
    sc.register("i", ["s3cret-value"])
    sc.register("i", ["12345"], ttl_s=10)
    import base64

    text = f"a s3cret-value b {base64.b64encode(b's3cret-value').decode()} code 12345"
    out = sc.scrub("i", text)
    assert "s3cret" not in out and "12345" not in out and out.count(MASK) == 3
    clock.advance(11)
    assert "12345" in sc.scrub("i", "code 12345")
    assert sc.scrub("other", "s3cret-value") == "s3cret-value"


def test_network_model_normalises():
    n = Network(egress="allow", hosts=("IMAP.Example.com.",))
    assert n.hosts == ("imap.example.com",)
