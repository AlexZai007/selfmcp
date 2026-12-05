"""ADR 0099: per-device / per-client MCP access from the Devices and MCP screens, the new
navigation and the Skills screen."""

from __future__ import annotations

from selfmcp_server.modules.permissions.access import client_key, device_key

from .conftest import Env, flash_of


async def test_device_page_sets_modes_per_mcp(full: Env) -> None:
    dev, svc = full.seeded["device"], full.seeded["svc"]  # type: ignore[attr-defined]
    page = (await full.get(f"/panel/devices/{dev.id}")).text
    assert f'name="mode_{svc.id}"' in page and "What AI on this device may use" in page
    r = await full.post(f"/panel/devices/{dev.id}/access",
                        {"who": "device", f"mode_{svc.id}": "off"})
    assert flash_of(r) == "access_saved"
    assert full.deps.access.of(device_key(dev.id)) == {svc.id: "off"}
    page = (await full.get(f"/panel/devices/{dev.id}")).text
    assert 'value="off" checked' in page
    assert "1 limit" in (await full.get("/panel/devices")).text
    await full.post(f"/panel/devices/{dev.id}/access", {"who": "device", f"mode_{svc.id}": "on"})
    assert full.deps.access.of(device_key(dev.id)) == {}


async def test_client_rule_only_for_a_client_of_this_device(full: Env) -> None:
    dev, svc = full.seeded["device"], full.seeded["svc"]  # type: ignore[attr-defined]
    conn = full.seeded["connection"]  # type: ignore[attr-defined]
    await full.post(f"/panel/devices/{dev.id}/access",
                    {"who": f"client:{conn.id}", f"mode_{svc.id}": "read"})
    assert full.deps.access.of(client_key(conn.id)) == {svc.id: "read"}
    r = await full.post(f"/panel/devices/{dev.id}/access",
                        {"who": "client:00000000-0000-0000-0000-000000000000",
                         f"mode_{svc.id}": "off"})
    assert flash_of(r) == "device_gone"
    # unknown modes are ignored
    await full.post(f"/panel/devices/{dev.id}/access", {"who": "device",
                                                        f"mode_{svc.id}": "everything"})
    assert full.deps.access.of(device_key(dev.id)) == {}


async def test_mcp_page_sets_modes_per_device(full: Env) -> None:
    dev, svc = full.seeded["device"], full.seeded["svc"]  # type: ignore[attr-defined]
    page = (await full.get(f"/panel/mcp/{svc.id}/access")).text
    assert "Devices that may use it" in page and f'name="mode_{dev.id}"' in page
    r = await full.post(f"/panel/mcp/{svc.id}/access", {f"mode_{dev.id}": "nosend"})
    assert flash_of(r) == "access_saved"
    assert full.deps.access.of(device_key(dev.id)) == {svc.id: "nosend"}


async def test_access_needs_the_session(full: Env) -> None:
    dev, svc = full.seeded["device"], full.seeded["svc"]  # type: ignore[attr-defined]
    full.client.cookies.clear()
    r = await full.post(f"/panel/devices/{dev.id}/access",
                        {"who": "device", f"mode_{svc.id}": "off"})
    assert r.status_code in (303, 401, 403)
    assert full.deps.access.of(device_key(dev.id)) == {}


async def test_sidebar_skills_and_area_redirects(full: Env) -> None:
    home = (await full.get("/panel/")).text
    assert 'class="side"' in home and 'aria-current="page"' in home
    assert (await full.get("/panel/settings")).headers["location"] == "/panel/devices"
    assert (await full.get("/panel/sharing")).headers["location"] == "/panel/share"
    skills = await full.get("/panel/skills")
    assert skills.status_code == 200 and "Skills" in skills.text
    devices = (await full.get("/panel/devices")).text
    assert 'class="set-nav"' in devices and "Devices &amp; access" in devices


async def test_connections_page_sets_client_modes(full: Env) -> None:
    svc, conn = full.seeded["svc"], full.seeded["connection"]  # type: ignore[attr-defined]
    page = (await full.get("/panel/advanced/connections")).text
    assert "Which MCPs this AI client may use" in page
    r = await full.post(f"/panel/advanced/connections/{conn.id}/access",
                        {f"mode_{svc.id}": "off"})
    assert flash_of(r) == "access_saved"
    assert full.deps.access.of(client_key(conn.id)) == {svc.id: "off"}
    r = await full.post("/panel/advanced/connections/00000000-0000-0000-0000-000000000000"
                        "/access", {f"mode_{svc.id}": "off"})
    assert flash_of(r) == "connection_gone"


async def test_revoking_a_device_drops_its_rules(full: Env) -> None:
    dev, svc = full.seeded["device"], full.seeded["svc"]  # type: ignore[attr-defined]
    full.deps.access.set_mode(device_key(dev.id), svc.id, "off")
    assert flash_of(await full.post(f"/panel/devices/{dev.id}/revoke")) == "device_revoked"
    assert full.deps.access.of(device_key(dev.id)) == {}
