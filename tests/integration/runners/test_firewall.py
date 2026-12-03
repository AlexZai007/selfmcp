"""deploy/docker-user.rules against real iptables, in a throwaway privileged container's own
network namespace (never the host's). The fake VPS e2e covers packets end to end."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from selfmcp_orchestrator.egress import FirewallFiles

from .conftest import ROOT

pytestmark = [pytest.mark.m2a, pytest.mark.runners]
IMAGE = "selfmcp-fakevps:dev"  # Ubuntu 24.04 + iptables (tests/fake_vps)


def test_rules_load_into_real_iptables(tmp_path: Path):
    if subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode:
        pytest.skip(f"{IMAGE} not built (make fakevps-up builds it)")
    fw = FirewallFiles(str(tmp_path), enabled=True)
    serial = fw.write("mail_w", "10.214.0.16/28", ["203.0.113.0/24"])
    script = (ROOT / "deploy" / "docker-user.rules").read_text()
    rules = (tmp_path / "mail_w.rules").read_text()
    cmd = ("set -e; iptables -N DOCKER-USER; mkdir -p /run/selfmcp-fw;"
           "printf '%s' \"$RULES\" > /run/selfmcp-fw/mail_w.rules;"
           "printf '%s' \"$SCRIPT\" > /tmp/r.sh; sh /tmp/r.sh apply; sh /tmp/r.sh apply;"
           "iptables -S SELFMCP-ALLOW; iptables -S DOCKER-USER; iptables -S SELFMCP-INPUT;"
           "iptables -S INPUT; echo ACK=$(cat /run/selfmcp-fw/mail_w.applied);"
           "sh /tmp/r.sh remove; iptables -S INPUT | grep -c SELFMCP || true;"
           "iptables -S DOCKER-USER")
    r = subprocess.run(["docker", "run", "--rm", "--privileged", "--network", "none",
                        "-e", f"RULES={rules}", "-e", f"SCRIPT={script}",
                        "--entrypoint", "sh", IMAGE, "-c", cmd],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    out = r.stdout.splitlines()
    assert "-A SELFMCP-ALLOW -s 10.214.0.16/28 -d 203.0.113.0/24 -j RETURN" in out
    assert "-A SELFMCP-ALLOW -s 10.214.0.0/16 -j DROP" in out
    assert out.count("-A DOCKER-USER -j SELFMCP-ALLOW") == 1  # idempotent
    assert out.count("-A INPUT -j SELFMCP-INPUT") == 1
    assert "-A SELFMCP-INPUT -s 10.214.0.0/16 -j DROP" in out
    assert "-A SELFMCP-INPUT -s 10.213.0.0/16 -j DROP" in out
    assert f"ACK={serial}" in out  # the orchestrator's start waits for this
    assert out[-2] == "0" and out[-1] == "-N DOCKER-USER"  # removed again
