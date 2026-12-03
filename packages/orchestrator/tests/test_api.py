"""HTTP API + client over ASGI, and the FakeOrchestrator WS-C3 uses."""

from __future__ import annotations

import httpx
import pytest

from selfmcp_orchestrator.app import build_app
from selfmcp_orchestrator.client import OrchestratorClient, OrchestratorError
from selfmcp_orchestrator.models import InstallSpec, RunSpec
from selfmcp_orchestrator.testing import FakeOrchestrator, fake_orchestrator, fake_settings

TOKEN = "orchestrator-test-token-0123456789"
ART = "ab" * 12


def spec(instance="svc", **kw) -> RunSpec:
    base = {"instance": instance, "connector": "echo", "runtime": "python", "artifact": ART,
            "command": ["python", "-m", "echo"], "mode": "service"}
    base.update(kw)
    return RunSpec.model_validate(base)


@pytest.fixture
async def api():
    o = await fake_orchestrator(fake_settings())
    await o.docker.volume_create(f"selfmcp-art-{ART}", {})
    app = build_app(o, TOKEN, manage_lifecycle=False)
    transport = httpx.ASGITransport(app=app)
    client = OrchestratorClient("http://orch", TOKEN, transport=transport)
    raw = httpx.AsyncClient(transport=transport, base_url="http://orch")
    yield o, client, raw
    await client.aclose()
    await raw.aclose()


async def test_auth_required(api):
    _, _, raw = api
    assert (await raw.get("/runners")).status_code == 401
    r = await raw.get("/runners", headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    assert (await raw.get("/healthz")).json()["socket_mode"] == "subpath"


async def test_no_docker_passthrough(api):
    _, _, raw = api
    h = {"Authorization": f"Bearer {TOKEN}"}
    for path in ("/containers/json", "/v1.45/containers/create", "/images/create", "/exec"):
        assert (await raw.post(path, headers=h)).status_code in (404, 405)


async def test_roundtrip_and_errors(api):
    o, client, raw = api
    st = await client.start(spec(secret_env={"API_KEY": "planted-secret-abc"}))
    assert st.state == "running" and st.app_token
    assert o.runners["svc"].spec.secret_env == {"API_KEY": "planted-secret-abc"}
    with pytest.raises(OrchestratorError) as e:
        await client.start(spec())
    assert e.value.status == 409 and e.value.code == "conflict"
    h = {"Authorization": f"Bearer {TOKEN}"}
    bad = spec().model_dump(mode="json") | {"privileged": True}
    r = await raw.post("/runners/svc/start", json=bad, headers=h)
    assert r.status_code == 422
    other = spec("other").model_dump(mode="json")
    r = await raw.post("/runners/svc/start", json=other, headers=h)
    assert r.status_code == 400
    assert [x.instance for x in await client.runners()] == ["svc"]
    await client.register_scrub("svc", ["answer-424242"], 60)
    assert "answer-424242" not in await client.logs("svc")
    assert (await client.stop("svc")).state == "stopped"
    res = await client.install(InstallSpec(kind="pypi", connector="x", identifier="p",
                                           version="1"))
    done = await client.install_status(res.id, wait_s=5)
    assert done.state == "done" and done.artifact


async def test_fake_orchestrator_same_rules():
    f = await FakeOrchestrator.create(service_budget_mb=100)
    await f.docker.volume_create(f"selfmcp-art-{ART}", {})
    await f.start(spec(limits={"memory_mb": 64}))
    with pytest.raises(OrchestratorError) as e:
        await f.start(spec("svc2", limits={"memory_mb": 64}))
    assert e.value.code == "budget_exceeded"
    assert (await f.status("svc")).state == "running"


async def test_path_params_validated_and_body_limit_not_header_based(api, monkeypatch):
    import selfmcp_orchestrator.app as app_mod

    o, _, raw = api
    h = {"Authorization": f"Bearer {TOKEN}"}
    await o.docker.volume_create("selfmcp-art-not-a-key", {})
    assert (await raw.delete("/artifacts/not-a-key", headers=h)).status_code == 422
    assert "selfmcp-art-not-a-key" in o.docker.volumes_
    assert (await raw.get("/runners/Bad.Id", headers=h)).status_code == 422
    r = await raw.get("/runners/svc/volumes/..x/usage", headers=h)
    assert r.status_code == 422
    monkeypatch.setattr(app_mod, "MAX_BODY", 1024)

    async def chunks():
        for _ in range(8):
            yield b"x" * 512  # streamed: no Content-Length header at all

    r = await raw.post("/runners/svc/start", content=chunks(), headers=h)
    assert r.status_code == 413
