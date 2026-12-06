"""``make e2e-update`` (PLAN M6 acceptance, ARCH §14.1, ADR 0076) on a fresh fake VPS.

The installer provisions the stack with connectors; the shipped updater overlay is added;
releases are signed here with a key made at run time and served from a file feed; images
come by digest from a registry on the bed's loopback. Then:

1. a good update (r2) applies: new digests running, maintenance off, history row;
2. a bad update (r3, `serve` exits) rolls back: r2 running again, writes made before the
   update kept, static and OAuth clients still accepted (the health gate's own checks on
   the old grants), the service connector running again, r3 marked bad;
3. a downgrade, expired metadata, a tampered file and the bad release again are refused,
   and nothing on the server changes;
4. a release whose migration fails (r5) rolls back without a database restore: an OAuth
   refresh rotated while the migration ran still works afterwards (no lost writes);
5. a release whose migration succeeds but whose app is broken (r6) rolls back onto the
   newer schema: the old version's migrate one-shot leaves it as is and the old app runs;
6. two stacks on one host (ADR 0106), each with its own updater: while one is in
   maintenance the other waits; a release that fails on the first (r7) is refused by the
   second without trying it; a good one (r8) rolls through both, one after the other.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e, pytest.mark.m6,
    pytest.mark.skipif(os.environ.get("SELFMCP_E2E_UPDATE") != "1",
                       reason="set by `make e2e-update` (needs Docker)"),
]


def wait_for(fn: Callable[[], Any], timeout: float, every: float = 3.0) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(every)
    raise AssertionError(f"condition not met in {timeout:.0f} s (last: {str(last)[-800:]})")


@pytest.fixture(scope="module")
def u() -> Any:
    import harness_update

    return harness_update


@pytest.fixture(scope="module")
def stand(u: Any) -> dict[str, Any]:
    from selfmcp_installer.provision import ProvisionConfig, provision

    h = u.bed
    h.down()
    h.up()
    sources = {k: v for k, v in h.packed_sources().items() if k.startswith(("event-burst",
                                                                             "fx-burst"))}
    cfg = ProvisionConfig.model_validate({
        "host": "127.0.0.1", "port": h.SSH_PORT, "user": "root",
        "password": h.root_password(), "key_path": h.STATE / "ssh" / "id_ed25519",
        "known_hosts_path": h.STATE / "ssh" / "known_hosts", "env": "fakevps",
        "hostname_chain": False, "vault": False, "site_address": h.SITE,
        "acme_ca": "https://pebble:14000/dir", "acme_root": h.pebble_minica(),
        "extra_hosts": {"pebble": h.pebble_ip()}, "bundle_dir": u.ROOT / "deploy",
        "images": {"app": {"ref": u.APP_IMAGE, "archive": h.app_archive(u.APP_IMAGE)},
                   "runner_python": {"ref": h.RUNNER_DEV,
                                     "archive": h.image_archive(h.RUNNER_DEV, "runner")},
                   "egress_proxy": {"ref": h.EGRESS_IMAGE,
                                    "archive": h.image_archive(h.EGRESS_IMAGE, "egress")}},
        "connectors": True,
        "overlay": {"compose.yaml": u.ROOT / "tests" / "e2e" / "update" /
                    "overlay.compose.yaml", **sources},
        "app_env": {"SELFMCP_CONNECTORS_SOURCES_DIR": "/opt/e2e"},
        "healthz_timeout": 240,
    })
    res = asyncio.run(provision(cfg))
    assert res.unavailable == [], res.to_json()

    refs = u.build_variants()
    u.load_into_bed([refs["r2"], refs["r3"], refs["r5"], refs["r6"], refs["r7"], refs["r8"],
                     u.UPDATER_IMAGE, u.REGISTRY_IMAGE])
    digests = u.push_to_bed_registry({**refs, "updater": u.UPDATER_IMAGE})
    rel = u.Releases()

    def images(app: str) -> dict[str, str]:
        # vaultd is not deployed on this bed; its pin is the r1 app image (never started)
        return {"app": digests[app], "orchestrator": digests[app], "vaultd": digests["r1"],
                "updater": digests["updater"]}

    made = {"r1": rel.make("r1", version="0.6.0", seq=1, images=images("r1")),
            "r2": rel.make("r2", version="0.6.1", seq=2, images=images("r2")),
            "r3": rel.make("r3", version="0.6.2", seq=3, images=images("r3")),
            "r4old": rel.make("r4old", version="0.6.3", seq=4, images=images("r2"),
                              published_at=datetime.now(UTC) - timedelta(days=40),
                              valid_days=30),
            "r5": rel.make("r5", version="0.6.5", seq=5, images=images("r5"),
                           migration_head="9999_e2e_broken"),
            "r6": rel.make("r6", version="0.6.6", seq=6, images=images("r6"),
                           migration_head="9998_e2e_added"),
            "r7": rel.make("r7", version="0.6.7", seq=7, images=images("r7"),
                           migration_head="9998_e2e_added"),
            "r8": rel.make("r8", version="0.6.8", seq=8, images=images("r8"),
                           migration_head="9998_e2e_added")}
    u.add_updater(rel.pub)
    u.put(made["r1"][0], f"{u.FEED}/init/release.json")
    u.put(made["r1"][1], f"{u.FEED}/init/release.json.minisig")
    st = u.updater("init --release /feed/init/release.json --signature "
                   "/feed/init/release.json.minisig --key /feed/key.pub", check=True)
    assert st["installed"]["seq"] == 1, st

    # an owner (so the health gate also proves OAuth refresh), a client token, a service
    # connector, all before any update
    pw = secrets.token_urlsafe(18)
    u.bed_sh("printf '%s\\n' \"$E2E_PW\" | docker compose exec -T app selfmcp admin "
             "bootstrap --token-file /data/e2e-owner-token --password-stdin >/dev/null",
             env={"E2E_PW": pw})
    token = h.static_token()
    assert token
    if "u_burst" not in u.instances():
        out = u.connector_cli("install /opt/e2e/fx-burst.yaml --ns burst --accept-effects")
        assert out["state"] == "running", out
    return {"made": made, "digests": digests, "token": token}


def client_works(u: Any, token: str) -> bool:
    os.environ["PROBE_STEPS"] = '[{"op": "search", "query": "burst events", "upstream": "burst"}]'
    try:
        res = u.bed.run_probe(token=token, extra_env=("PROBE_STEPS",))
    finally:
        os.environ.pop("PROBE_STEPS", None)
    return any(n.endswith("burst") for n in res["steps"][0].get("names", []))


def burst_running(u: Any) -> bool:
    return (u.instances().get("u_burst", {}).get("state") == "running"
            and any(n.startswith("selfmcp-run-u_burst") for n in u.running_containers()))


def maintenance_off(u: Any) -> bool:
    v = u.psql("SELECT value_json::text FROM settings WHERE key = 'maintenance'")
    return v == "" or '"on": false' in v


def test_good_update_applies_on_schedule(u: Any, stand: dict[str, Any]) -> None:
    """Nobody runs a command: the daemon's own tick does the daily check, plans the
    release in the night window, waits for it and applies it."""
    assert wait_for(lambda: client_works(u, stand["token"]), 120)
    u.publish(*stand["made"]["r2"])
    u.updater_clock_near_window_end(2)
    u.a_day_passes()
    seen: dict[str, Any] = {}

    def installed() -> bool:
        st = u.updater("status")
        if st.get("pending"):
            seen["pending"] = st["pending"]
        return st["installed"]["seq"] == 2 and st.get("run") is None

    wait_for(installed, 600, every=2.0)
    assert seen.get("pending", {}).get("reason") == "window", seen  # it waited for it
    assert u.service_image("app") == stand["digests"]["r2"]
    assert u.service_image("orchestrator") == stand["digests"]["r2"]
    assert u.service_image("updater") == u.UPDATER_IMAGE  # never redeploys itself
    st = u.updater("status")
    assert st["installed"]["seq"] == 2 and st.get("run") is None, st
    assert maintenance_off(u)
    assert wait_for(lambda: burst_running(u), 120)
    assert client_works(u, stand["token"])
    assert u.psql("SELECT outcome FROM update_run WHERE to_seq = 2") == "done"


def test_bad_update_rolls_back_without_losing_writes(u: Any, stand: dict[str, Any]) -> None:
    before = u.bed.static_token()  # a write right before the update
    assert before
    u.publish(*stand["made"]["r3"])
    out = u.updater("apply-now")
    assert out["outcome"] == "rolled_back", out
    assert u.service_image("app") == stand["digests"]["r2"]
    st = u.updater("status")
    assert st["installed"]["seq"] == 2, st
    assert 3 in st["bad_seqs"], st
    assert maintenance_off(u)
    assert wait_for(lambda: burst_running(u), 120)  # the service connector resumed
    assert client_works(u, stand["token"])  # clients stay logged in
    assert client_works(u, before)  # the write made just before the update is there
    row = u.psql("SELECT outcome || ' ' || coalesce(failed_phase, '') FROM update_run "
                 "WHERE to_seq = 3")
    assert row.startswith("rolled_back"), row


@pytest.mark.parametrize(("which", "refusal"), [
    ("r1", "downgrade"), ("r4old", "expired"), ("tampered", "bad_signature"),
    ("r3", "marked_bad")])
def test_refusals_change_nothing(u: Any, stand: dict[str, Any], which: str,
                                 refusal: str) -> None:
    made = stand["made"]
    if which == "tampered":
        u.publish(*made["r2"], tamper=True)
    else:
        u.publish(*made[which])
    out = u.updater("apply-now")
    assert out["outcome"] == "rejected", out
    assert refusal in str(out), out
    assert u.service_image("app") == stand["digests"]["r2"]
    assert u.updater("status")["installed"]["seq"] == 2
    assert maintenance_off(u)


def test_failed_migration_keeps_writes_made_during_maintenance(u: Any,
                                                               stand: dict[str, Any]) -> None:
    import threading

    grant = u.oauth_grant()  # a signed-in client, before the update
    u.publish(*stand["made"]["r5"])
    result: dict[str, Any] = {}
    t = threading.Thread(target=lambda: result.update(u.updater("apply-now")))
    t.start()
    # the snapshot is taken; the migration runs (and waits) before it fails
    wait_for(lambda: u.updater_phase() == "migrate", 300, every=1.0)
    code, rotated = u.oauth_refresh(grant)  # sign-in keeps working in maintenance
    assert code == 200 and rotated, code
    t.join(900)
    assert result.get("outcome") == "rolled_back", result
    st = u.updater("status")
    assert st["history"][0]["failed_phase"] == "migrate", st["history"][0]
    assert "restore_db" not in [p for p, _ in st["history"][0]["steps"]]
    assert 5 not in st["bad_seqs"] and st["installed"]["seq"] == 2, st
    assert u.psql("SELECT version_num FROM alembic_version") == u.HEAD
    assert u.psql("SELECT to_regclass('e2e_probe_broken')") == ""  # rolled back by Postgres
    assert maintenance_off(u)
    # the refresh token rotated during maintenance is the live one: the client stays in
    code, _ = u.oauth_refresh({**grant, "refresh_token": rotated})
    assert code == 200, code
    assert client_works(u, stand["token"])


def test_rollback_onto_a_newer_schema(u: Any, stand: dict[str, Any]) -> None:
    u.publish(*stand["made"]["r6"])
    out = u.updater("apply-now")
    assert out["outcome"] == "rolled_back", out
    st = u.updater("status")
    assert 6 in st["bad_seqs"] and st["installed"]["seq"] == 2, st
    assert u.service_image("app") == stand["digests"]["r2"]
    # expand-only: the new table stays, the old code runs on it
    assert u.psql("SELECT version_num FROM alembic_version") == "9998_e2e_added"
    assert u.psql("SELECT to_regclass('e2e_probe_added')") == "e2e_probe_added"
    assert maintenance_off(u)
    assert wait_for(lambda: burst_running(u), 120)
    assert client_works(u, stand["token"])


def _while_a_updates(u: Any, then: Callable[[], Any]) -> tuple[dict[str, Any], Any]:
    """Start "update now" on stack A, call ``then`` while A is in maintenance."""
    import threading

    result: dict[str, Any] = {}
    t = threading.Thread(target=lambda: result.update(u.updater("apply-now")))
    t.start()
    wait_for(lambda: u.updater_phase() not in ("", "maintenance"), 300, every=0.5)
    during = then()
    t.join(1800)
    return result, during


def _b_apply_now(u: Any) -> dict[str, Any]:
    """B's CLI, retried while B's own daemon holds its lock (it may be checking too)."""
    def go() -> dict[str, Any] | None:
        out = u.updater_b("apply-now")
        return None if out.get("error") == "busy" else out
    return dict(wait_for(go, 900, every=3.0))


def test_two_stacks_roll_one_at_a_time_and_a_bad_release_stops_at_the_first(
        u: Any, stand: dict[str, Any]) -> None:
    made, digests = stand["made"], stand["digests"]
    u.add_stack_b(*made["r2"])
    assert wait_for(u.stack_b_healthy, 300)
    assert u.stack_b_image("app") == digests["r2"]

    # a bad release: A is the canary, B never enters maintenance for it
    u.publish(*made["r7"])
    a_out, b_during = _while_a_updates(u, lambda: _b_apply_now(u))
    assert b_during["outcome"] == "waiting" and "another stack" in b_during["message"], \
        b_during
    assert a_out.get("outcome") == "rolled_back", a_out
    b_out = _b_apply_now(u)
    assert b_out["outcome"] == "rejected" and "marked_bad" in b_out["message"], b_out
    b_st = u.updater_b("status")
    assert b_st["installed"]["seq"] == 2 and not any(
        h["to_seq"] == 7 for h in b_st.get("history", [])), b_st
    assert u.stack_b_image("app") == digests["r2"] and u.stack_b_healthy()

    # a good release rolls through both, one after the other
    u.publish(*made["r8"])
    a_out, b_during = _while_a_updates(u, lambda: _b_apply_now(u))
    assert a_out.get("outcome") == "done", a_out
    assert b_during["outcome"] == "waiting", b_during
    assert u.service_image("app") == digests["r8"]
    b_out = _b_apply_now(u)  # or B's own tick already applied it
    assert b_out["outcome"] in ("done", "up_to_date"), b_out
    assert u.updater_b("status")["installed"]["seq"] == 8
    assert u.stack_b_image("app") == digests["r8"] and wait_for(u.stack_b_healthy, 120)
    assert client_works(u, stand["token"])
