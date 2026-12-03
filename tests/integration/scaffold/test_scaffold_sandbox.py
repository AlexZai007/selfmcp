"""``connectors_test`` end to end: scaffold from the real templates, run their tests in the
real sandbox container (network none, 256 MB, uid 10001), see failures and the missing
network (ADR 0057)."""

from __future__ import annotations

import pytest

from selfmcp_core.clock import FrozenClock
from selfmcp_orchestrator.testing import FakeOrchestrator
from selfmcp_server.connectors.scaffold import (
    MemoryScaffoldStore,
    ScaffoldManager,
    ScaffoldSettings,
    default_templates,
)
from selfmcp_server.connectors.scaffold.sandbox import OrchestratorSandbox

pytestmark = [pytest.mark.m4, pytest.mark.scaffold, pytest.mark.runners]

NET_TEST_PY = '''
import socket


def test_no_network():
    s = socket.socket()
    s.settimeout(3)
    try:
        s.connect(("1.1.1.1", 443))
    except OSError:
        return
    raise AssertionError("network reachable from the sandbox")


def test_cannot_resolve():
    try:
        socket.getaddrinfo("pypi.org", 443)
    except OSError:
        return
    raise AssertionError("DNS works in the sandbox")
'''


@pytest.fixture
def mgr(engine, tmp_path):
    return ScaffoldManager(root=tmp_path / "user", sources_dir=tmp_path / "src",
                           reviews_dir=tmp_path / "rev",
                           templates=default_templates(ScaffoldSettings()),
                           store=MemoryScaffoldStore(),
                           sandbox=OrchestratorSandbox(FakeOrchestrator(engine)),
                           clock=FrozenClock())


async def test_python_template_tests_pass_offline(mgr):
    await mgr.scaffold("py-tool", "python", "says hello", principal_id="owner",
                       connection_id=None)
    r = await mgr.test("py-tool", connection_id=None)
    assert r.status == "passed", r.log
    await mgr.write_file("py-tool", "tests/test_net.py", NET_TEST_PY, principal_id="owner")
    r = await mgr.test("py-tool", connection_id=None)
    assert r.status == "passed", r.log  # both network probes fail inside, as they must
    await mgr.write_file("py-tool", "tests/test_bad.py", "def test_x():\n    assert 1 == 2\n",
                         principal_id="owner")
    r = await mgr.test("py-tool", connection_id=None)
    assert r.status == "failed" and "1 failed" in r.log


async def test_node_template_tests_pass_offline(mgr):
    await mgr.scaffold("node-tool", "node", "says hello", principal_id="owner",
                       connection_id=None)
    r = await mgr.test("node-tool", connection_id=None)
    assert r.status == "passed", r.log
    await mgr.write_file("node-tool", "test/net.test.js",
                         "import test from 'node:test';\nimport assert from 'node:assert';\n"
                         "import dns from 'node:dns/promises';\n"
                         "test('no dns', async () => {\n"
                         "  await assert.rejects(dns.lookup('registry.npmjs.org'));\n});\n",
                         principal_id="owner")
    r = await mgr.test("node-tool", connection_id=None)
    assert r.status == "passed", r.log


async def test_timeout_is_enforced(engine, tmp_path):
    from selfmcp_orchestrator.models import SandboxSpec
    from selfmcp_server.connectors.scaffold.projects import pack_for_tests

    d = tmp_path / "p"
    (d / "tests").mkdir(parents=True)
    (d / "tests" / "test_sleep.py").write_text("import time\n\ndef test_s():\n"
                                               "    time.sleep(60)\n")
    import base64
    import hashlib

    data = pack_for_tests(d)
    res = await engine.sandbox(SandboxSpec(language="python",
                                           source_b64=base64.b64encode(data).decode(),
                                           source_sha256=hashlib.sha256(data).hexdigest(),
                                           timeout_s=5))
    assert res.status == "timeout"
