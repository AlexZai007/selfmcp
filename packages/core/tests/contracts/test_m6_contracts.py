"""M6 contracts (ADR 0074): release.json, decide, apply window, updater phases and
rollback rule, backups, export archive format and table policy, statistics payload."""

import json
import random
from datetime import UTC, date, datetime, timedelta

import pytest

from selfmcp_core.contracts import backups, bundle, releases, stats, updater
from selfmcp_core.contracts.releases import (
    Apply,
    InstalledRelease,
    Reject,
    ReleaseError,
    Wait,
    decide,
    parse_release,
    pick_apply_at,
)
from selfmcp_core.db.expand_only import check_source
from selfmcp_core.testing.m6_fakes import (
    FakeVerifier,
    fake_key,
    fake_sign,
    images_for,
    release,
)

pytestmark = pytest.mark.m6
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def installed(seq: int = 1, channel: releases.Channel = "stable") -> InstalledRelease:
    return InstalledRelease(version=f"0.{seq}.0", seq=seq,
                            migration_head="0009_m5_tool_call_write_key",
                            images=images_for(f"0.{seq}.0"), channel=channel)


# ------------------------------------------------------------------ release.json


def test_release_round_trip_is_exact_bytes():
    r = release(seq=4, changelog="Fixes.")
    assert parse_release(r.to_bytes()) == r
    doc = json.loads(r.to_bytes())
    assert doc["schema"] == "selfmcp.release/v1" and doc["version"] == "0.4.0"


@pytest.mark.parametrize("mutate,match", [
    (lambda d: d.update(extra=1), "unknown key"),
    (lambda d: d["images"].update(app="ghcr.io/x/app:latest"), "pinned"),
    (lambda d: d["images"].pop("vaultd"), "missing"),
    (lambda d: d.update(expires_at="2026-03-01T00:00:00Z"), "within 30 days"),
    (lambda d: d.update(expires_at="2025-12-01T00:00:00Z"), "after published_at"),
    (lambda d: d.update(seq=0), "seq"),
    (lambda d: d.update(seq=True), "seq"),
    (lambda d: d.update(min_from=9), "lower than seq"),
    (lambda d: d.update(channel="nightly"), "channel"),
    (lambda d: d.update(migration_head="head"), "migration_head"),
    (lambda d: d.update(version="latest"), "version"),
    (lambda d: d.update(changelog="x" * 4001), "changelog"),
    (lambda d: d.update(next_key="not a key"), "public key"),
    (lambda d: d.update(schema="selfmcp.release/v2"), "v1"),
])
def test_release_parser_refuses(mutate, match):
    d = json.loads(release(seq=4).to_bytes())
    mutate(d)
    with pytest.raises(ReleaseError, match=match):
        parse_release(json.dumps(d).encode())


def test_release_size_cap():
    with pytest.raises(ReleaseError, match="too large"):
        parse_release(b" " * (releases.MAX_RELEASE_BYTES + 1))


def test_check_signed_verifies_before_parsing():
    k = fake_key()
    raw = release(seq=2).to_bytes()
    sig = fake_sign(raw, k)
    assert releases.check_signed(raw, sig, releases.KeyRing(k), FakeVerifier()).seq == 2
    with pytest.raises(releases.BadSignature):
        releases.check_signed(b"{}" + raw, sig, releases.KeyRing(k), FakeVerifier())
    with pytest.raises(releases.BadSignature):
        releases.check_signed(raw, sig, releases.KeyRing(fake_key("other")), FakeVerifier())


def test_digest_of():
    ref = images_for("1.0.0")["app"]
    assert releases.digest_of(ref).startswith("sha256:")
    with pytest.raises(ReleaseError):
        releases.digest_of("ghcr.io/x/app:1.0")


# ------------------------------------------------------------------ decide


def test_decide_refusals_in_order():
    r = release(seq=3, published_at=T0)
    late = T0 + timedelta(days=4)
    assert isinstance(v := decide(r, installed(3), late), Reject) and v.reason == "downgrade"
    assert isinstance(v := decide(r, installed(5), late), Reject) and v.reason == "downgrade"
    v = decide(r, installed(1), T0 + timedelta(days=15))
    assert isinstance(v, Reject) and v.reason == "expired"
    v = decide(release(seq=3, min_from=2, published_at=T0), installed(1), late)
    assert isinstance(v, Reject) and v.reason == "too_old"
    v = decide(r, installed(1), late, bad_seqs=frozenset({3}))
    assert isinstance(v, Reject) and v.reason == "marked_bad"
    v = decide(release(seq=3, channel="alpha", published_at=T0), installed(1), late)
    assert isinstance(v, Reject) and v.reason == "wrong_channel"


def test_decide_lag_hold_window():
    r = release(seq=3, published_at=T0)
    v = decide(r, installed(1), T0 + timedelta(hours=71))
    assert isinstance(v, Wait) and v.reason == "lag" and v.until == T0 + timedelta(hours=72)
    v = decide(r, installed(1), T0 + timedelta(days=4), held=True)
    assert isinstance(v, Wait) and v.reason == "held" and v.until is None
    at = T0 + timedelta(days=4, hours=3)
    v = decide(r, installed(1), T0 + timedelta(days=4), apply_at=at)
    assert isinstance(v, Wait) and v.reason == "window"
    assert isinstance(decide(r, installed(1), at, apply_at=at), Apply)


def test_alpha_channel_has_no_lag():
    r = release(seq=3, channel="alpha", published_at=T0)
    assert isinstance(decide(r, installed(1, "alpha"), T0 + timedelta(minutes=5)), Apply)


@pytest.mark.parametrize("offset_h", [0, 3, -5, 9])
def test_apply_window_is_local_three_to_five(offset_h):
    off = timedelta(hours=offset_h)
    rng = random.Random(7)
    for start in (T0, T0 + timedelta(hours=4), T0 + timedelta(hours=13, minutes=7)):
        at = pick_apply_at(start, off, rng)
        local = at + off
        assert at >= start
        assert 3 <= local.hour < 5 or (local.hour == 5 and local.minute == 0)
        assert at - start < timedelta(days=1, hours=2)


# ------------------------------------------------------------------ updater phases


def run(**kw) -> updater.UpdateRun:
    base = dict(id="upd_1", from_version="0.1.0", from_seq=1, from_images=images_for("0.1.0"),
                from_head="0009_m5_tool_call_write_key", to_version="0.2.0", to_seq=2,
                to_images=images_for("0.2.0"), to_head="0010_m6_ops_history", started_at=T0)
    base.update(kw)
    return updater.UpdateRun(**base)  # type: ignore[arg-type]


def walk(r: updater.UpdateRun, *phases: updater.Phase) -> updater.UpdateRun:
    for i, p in enumerate(phases):
        r = updater.advance(r, p, T0 + timedelta(seconds=i + 1))
    return r


def test_happy_path_follows_apply_order():
    r = walk(run(), *updater.APPLY_ORDER[1:])
    assert r.phase == "done" and r.finished_at is not None and r.failed_phase is None
    assert [p for p, _ in r.steps] == list(updater.APPLY_ORDER[1:])


def test_illegal_moves_refused():
    with pytest.raises(updater.IllegalTransition):
        updater.advance(run(), "migrate", T0)  # snapshot first
    with pytest.raises(updater.IllegalTransition):
        updater.advance(walk(run(), "snapshot", "pull"), "restore_db", T0)
    with pytest.raises(updater.IllegalTransition):
        updater.advance(walk(run(), "snapshot", "pull", "migrate", "up"), "restore_db", T0)


@pytest.mark.parametrize("path,restore,vaultd", [
    (("snapshot", "rollback"), False, False),  # disk full: environment
    (("snapshot", "pull", "rollback"), False, False),  # registry down
    (("snapshot", "pull", "migrate", "rollback"), False, False),  # rolled back by Postgres
    (("snapshot", "pull", "migrate", "restore_db"), True, False),  # half applied
    (("snapshot", "pull", "migrate", "up", "rollback"), False, True),
    (("snapshot", "pull", "migrate", "up", "health", "rollback"), False, True),
])
def test_rollback_plan(path, restore, vaultd):
    r = walk(run(), *path)
    plan = updater.rollback_plan(r)
    assert plan.restore_db is restore
    assert plan.mark_bad is False  # only on the driver's evidence
    assert updater.rollback_plan(r, release_fault=True).mark_bad is True
    assert plan.recreate_vaultd is vaultd  # images_for differs per version
    assert plan.redeploy_images == r.from_images


def test_rollback_plan_unpins_what_the_release_added():
    extra = dict(images_for("0.2.0"), **{"runner-node": "r/n@sha256:" + "e" * 64})
    r = walk(run(to_images=extra), "snapshot", "pull", "migrate", "up", "rollback")
    assert updater.rollback_plan(r).unpin == {"runner-node"}


def test_frozen_when_installed_metadata_expired():
    st = updater.UpdaterState(installed=installed(1), trusted_key=fake_key().to_text(),
                              installed_expires_at=T0 + timedelta(days=14))
    assert not st.frozen(T0) and st.frozen(T0 + timedelta(days=14))
    assert updater.UpdaterState.loads(st.dumps()) == st


def test_vaultd_untouched_when_its_digest_is_unchanged():
    same = dict(images_for("0.2.0"), vaultd=images_for("0.1.0")["vaultd"])
    r = walk(run(to_images=same), "snapshot", "pull", "migrate", "up", "health", "rollback")
    assert updater.rollback_plan(r).recreate_vaultd is False


def test_state_round_trip_and_history_cap():
    r = walk(run(), *updater.APPLY_ORDER[1:])
    st = updater.UpdaterState(installed=installed(1), trusted_key=fake_key().to_text(),
                              held=True, bad_seqs=frozenset({7}),
                              pending=updater.Pending(2, "0.2.0", T0, "window"),
                              last_check_at=T0, last_reject=("expired", "x"), run=r)
    assert updater.UpdaterState.loads(st.dumps()) == st
    for _ in range(updater.HISTORY_KEEP + 3):
        st = st.finish_run()
        st = updater.UpdaterState(**{**st.__dict__, "run": r})
    assert len(st.history) == updater.HISTORY_KEEP
    row = updater.UpdateHistoryRow.of(r)
    assert row.outcome == "done"


def test_health_report_needs_every_check_in_time():
    ok = tuple(updater.HealthResult(n, True) for n in updater.HEALTH_CHECKS)
    assert updater.HealthReport(ok, 10).ok
    assert not updater.HealthReport(ok, 121).ok
    assert updater.HealthReport(ok[:-1], 10).failed() == ["vaultd"]


def test_maintenance_round_trip_and_error():
    m = updater.Maintenance(on=True, reason="update", since=T0)
    assert updater.Maintenance.from_json(m.to_json()) == m
    assert updater.Maintenance.from_json(None) == updater.Maintenance(on=False)
    e = updater.maintenance_tool_error(m)
    assert e["retryable"] and e["retry_after_s"] == 120 and "2 min" in e["message"]


# ------------------------------------------------------------------ backups


@pytest.mark.parametrize("kind,settings,repo", [
    ("s3", {"bucket": "b", "access_key_id": "a"}, "s3:https://s3.amazonaws.com/b/selfmcp"),
    ("s3", {"bucket": "b", "access_key_id": "a", "endpoint": "https://minio.test/"},
     "s3:https://minio.test/b/selfmcp"),
    ("r2", {"account_id": "acc", "bucket": "b", "access_key_id": "a"},
     "s3:https://acc.r2.cloudflarestorage.com/b/selfmcp"),
    ("b2", {"bucket": "b", "key_id": "k"}, "b2:b:selfmcp"),
    ("sftp", {"host": "backup.test", "user": "u", "path": "srv/bk/"},
     "sftp:u@backup.test:/srv/bk/selfmcp"),
])
def test_repository_strings(kind, settings, repo):
    assert backups.BackupTarget(kind, settings).repository() == repo


def test_target_rules():
    with pytest.raises(backups.TargetError, match="missing"):
        backups.BackupTarget("s3", {"bucket": "b"}).repository()
    with pytest.raises(backups.TargetError, match="https"):
        backups.BackupTarget("s3", {"bucket": "b", "access_key_id": "a",
                                    "endpoint": "http://x"}).repository()
    assert not backups.cleanup_allowed(backups.BackupTarget("none", {}))
    assert not backups.cleanup_allowed(None)
    b2 = backups.BackupTarget("b2", {"bucket": "b", "key_id": "k"})
    assert not backups.cleanup_allowed(b2)  # a target alone: no backup has run yet
    assert backups.cleanup_allowed(b2, "2026-12-04T02:30:00+00:00")
    assert set(backups.BackupTarget("s3", {}).env_names().values()) == {
        "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"}


def test_backup_sources():
    names = {s.name for s in backups.sources_for(files_opt_in=False)}
    assert "files" not in names
    assert {"pg_dump", "notes", "outbox_sent", "connector_volumes", "connector_sources",
            "server_key_wrapped"} <= names
    paths = {s.path for s in backups.BACKUP_SOURCES}
    assert not paths & set(backups.NEVER_BACKED_UP)
    assert backups.RETENTION.forget_args()[:6] == (
        "--keep-daily", "7", "--keep-weekly", "4", "--keep-monthly", "6")


def test_restore_order():
    backups.check_restore_order(backups.RESTORE_ORDER[:4])
    with pytest.raises(ValueError):
        backups.check_restore_order(("fetch", "stop"))
    assert backups.RESTORE_ORDER.index("database") < backups.RESTORE_ORDER.index("migrate") \
        < backups.RESTORE_ORDER.index("vault_unlock") < backups.RESTORE_ORDER.index("hostname")


# ------------------------------------------------------------------ export archive


def header(**kw) -> bundle.BundleHeader:
    slot = bundle.KeySlot("recovery", b"s" * 16, b"w" * (12 + 32 + 16), {"name": "hkdf"})
    base = dict(created_at=T0, app_version="0.2.0", migration_head="0010_m6_ops_history",
                source_mode="local", nonce_prefix=b"n" * 8, slots=(slot,))
    base.update(kw)
    return bundle.BundleHeader(**base)  # type: ignore[arg-type]


def test_header_round_trip_and_canonical_form():
    h = header()
    assert bundle.parse_header(h.to_bytes()) == h
    pretty = json.dumps(json.loads(h.to_bytes()), indent=1).encode()
    with pytest.raises(bundle.BundleError, match="canonical"):
        bundle.parse_header(pretty)


@pytest.mark.parametrize("slots,match", [
    ((), "recovery"),
    ((bundle.KeySlot("password", b"s" * 16, b"w" * 60),), "recovery"),
    ((bundle.KeySlot("recovery", b"s" * 16, b"w" * 60),) * 2, "duplicate"),
    ((bundle.KeySlot("recovery", b"s" * 4, b"w" * 60),), "slot"),
])
def test_header_slot_rules(slots, match):
    with pytest.raises(bundle.BundleError, match=match):
        bundle.parse_header(header(slots=slots).to_bytes())


def test_frame_nonce_and_aad_are_unique():
    nonces = {bundle.frame_nonce(b"p" * 8, i) for i in range(1000)}
    assert len(nonces) == 1000 and all(len(n) == 12 for n in nonces)
    d = header().digest()
    assert bundle.frame_aad(d, 3, False) != bundle.frame_aad(d, 3, True)


def test_hkdf_matches_rfc5869_case_1():
    ikm = bytes.fromhex("0b" * 22)
    salt = bytes.fromhex("000102030405060708090a0b0c")
    info = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9")
    okm = bundle.hkdf_sha256(ikm, salt, info, 42)
    assert okm.hex() == ("3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf"
                         "34007208d5b887185865")
    assert len(bundle.recovery_kek(b"\x01" * 32, b"s" * 16)) == 32
    with pytest.raises(bundle.BundleError):
        bundle.recovery_kek(b"\x01" * 16, b"s" * 16)


@pytest.mark.parametrize("name", [
    "/etc/passwd", "../x", "notes/../../x", "a//b", "a/./b", "a\\b", "a\x00b", "C:x"])
def test_unsafe_member_names(name):
    with pytest.raises(bundle.BundleError):
        bundle.safe_member_name(name)


def test_member_rules():
    assert bundle.safe_member_name("files/Заметки о встрече.pdf")
    assert bundle.check_member("files/a", "file", 10) == "file"
    for t in ("symlink", "hardlink", "chr", "fifo"):
        with pytest.raises(bundle.BundleError):
            bundle.check_member("files/a", t, 0)


def manifest_json(**kw):
    m = {"schema": bundle.MANIFEST_SCHEMA, "app_version": "0.2.0",
         "migration_head": "0010_m6_ops_history", "created_at": T0.isoformat(),
         "tables": list(bundle.EXPORT_TABLES), "device_count": 2,
         "entries": [{"path": p, "sha256": "a" * 64, "size": 1, "section": s}
                     for s, p in (("db", "db/data.dump"), ("notes", "notes.bundle"),
                                  ("server_key", "secrets/server.key.wrapped"))]}
    m.update(kw)
    return m


def test_manifest_round_trip_and_rules():
    m = bundle.ExportManifest.from_json(manifest_json())
    assert bundle.ExportManifest.from_json(m.to_json()) == m
    with pytest.raises(bundle.BundleError, match="never moves"):
        bundle.ExportManifest.from_json(manifest_json(tables=["device", "token"]))
    with pytest.raises(bundle.BundleError, match="lacks"):
        bundle.ExportManifest.from_json(manifest_json(entries=[]))


@pytest.mark.parametrize("section,path", [
    ("files", "setup/state.json"),  # would rewrite the statistics choice
    ("files", "secrets/local-token"),  # would replace the local client's token
    ("files", "files/"),
    ("skills", "secrets/server.key"),
    ("connector_sources", "connectors/volumes/x"),
    ("db", "db/other.dump"),
    ("server_key", "secrets/server.key"),
    ("settings", "setup/state.json"),
])
def test_manifest_entry_must_stay_inside_its_section(section, path):
    """A forged archive cannot place a file outside its section (ADR 0080 #2)."""
    m = manifest_json()
    m["entries"].append({"path": path, "sha256": "b" * 64, "size": 1, "section": section})
    with pytest.raises(bundle.BundleError, match=r"outside its section|unsafe"):
        bundle.ExportManifest.from_json(m)


def test_manifest_entries_inside_their_sections_pass():
    m = manifest_json()
    m["entries"] += [{"path": p, "sha256": "b" * 64, "size": 1, "section": s} for s, p in (
        ("files", "files/a/b.txt"), ("skills", "skills/s/SKILL.md"),
        ("app_keys", "secrets/keys/outbox.key"), ("settings", "settings.json"),
        ("connector_volumes", "connectors/volumes/i/v/f"))]
    assert len(bundle.ExportManifest.from_json(m).entries) == 8


def test_table_policy_devices_move_tokens_do_not():
    assert {"device", "device_fact", "owner", "vault_item", "outbox"} <= set(
        bundle.EXPORT_TABLES)
    assert {"token", "auth_code", "client_connection", "oauth_client", "panel_session",
            "upstream_oauth_state"} <= bundle.NEVER_EXPORTED
    assert not set(bundle.EXPORT_TABLES) & bundle.NEVER_EXPORTED


def test_every_model_table_has_a_policy():
    import selfmcp_core.db.models as models

    assert bundle.unclassified(list(models.Base.metadata.tables)) == []
    assert bundle.unclassified(["alembic_version", "procrastinate_jobs", "tool_call_y2026m01",
                                "tool_call_default", "brand_new"]) == ["brand_new"]


def test_import_head_rule():
    assert bundle.can_import("0010_a", "0010_a") and bundle.can_import("0009_a", "0012_b")
    assert not bundle.can_import("0011_a", "0010_b")


# ------------------------------------------------------------------ statistics


def payload(**kw) -> stats.StatsPayload:
    inp = stats.StatsInputs(version="0.2.0", platform="linux", ram_mb=1990, mode="cloud",
                            clients_by_family={"claude-code": 2, "codex": 150},
                            modules_on=["notes", "vault", "my-private-thing"],
                            errors_by_kind={"timeout": 3, "secret_leak": 9},
                            health={"auto_fixes": 12},
                            catalog_ids_installed=["github", "my-own-connector"])
    return stats.build_payload(inp, allow_list={"github", "slack"},
                               daily_id=kw.get("daily_id", "0" * 32))


def test_payload_fields_and_buckets():
    p = payload()
    d = json.loads(p.to_bytes())
    assert tuple(sorted(d)) == tuple(sorted(stats.STATS_FIELDS))
    assert d["ram_bucket"] == "2-4G" and d["os_bucket"] == "linux"  # a "2 GB" VPS
    assert d["client_family_buckets"] == {"claude-code": "1-10", "claude-web": "0",
                                          "codex": "100+", "other": "0"}
    assert d["modules"] == ["notes", "vault"]  # unknown module dropped
    assert d["error_kinds"] == {"timeout": "1-10"}  # unknown kind dropped
    assert d["catalog_ids_allow_listed"] == ["github"]  # own connector never sent
    assert d["health_counters"]["auto_fixes"] == "11-100"


def test_payload_snapshot():
    """Statistics payload snapshot (PLAN M6 acceptance): this exact text is the wire."""
    assert payload().to_bytes().decode() == (
        '{"catalog_ids_allow_listed":["github"],"client_family_buckets":{"claude-code":'
        '"1-10","claude-web":"0","codex":"100+","other":"0"},"daily_id":'
        '"00000000000000000000000000000000","error_kinds":{"timeout":"1-10"},'
        '"health_counters":{"auto_fixes":"11-100","expired_drafts":"0",'
        '"hallucinated_calls":"0","zero_result_searches":"0"},"mode":"cloud",'
        '"modules":["notes","vault"],"os_bucket":"linux","ram_bucket":"2-4G",'
        '"version":"0.2.0"}')


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(client_address="any"),
    lambda d: d.pop("daily_id"),
    lambda d: d.update(daily_id="install-1"),
    lambda d: d.update(mode="hybrid"),
    lambda d: d["client_family_buckets"].update(cursor="1-10"),
    lambda d: d["client_family_buckets"].update(codex=150),
    lambda d: d.update(modules=["notes", "notes"]),
    lambda d: d.update(catalog_ids_allow_listed=["Has Spaces"]),
    lambda d: d.update(version="0.2.0 (host=box)"),
])
def test_relay_refuses_anything_else(mutate):
    d = json.loads(payload().to_bytes())
    mutate(d)
    with pytest.raises(stats.PayloadError):
        stats.parse_relay_body(json.dumps(d).encode())


def test_relay_allow_list_and_size():
    body = payload().to_bytes()
    assert stats.parse_relay_body(body, allow_list={"github"})
    with pytest.raises(stats.PayloadError, match="allow-list"):
        stats.parse_relay_body(body, allow_list={"slack"})
    with pytest.raises(stats.PayloadError, match="too large"):
        stats.parse_relay_body(b" " * 5000)


def test_nothing_sent_before_the_wizard_choice():
    assert not stats.stats_enabled(None, True, "https://relay.test")
    assert not stats.stats_enabled(True, False, "https://relay.test")
    assert not stats.stats_enabled(True, True, None)  # ADR 0002 Q4: no endpoint yet
    assert not stats.stats_enabled(False, True, "https://relay.test")
    assert stats.stats_enabled(True, True, "https://relay.test")


def test_daily_id_rotates_and_is_random():
    a = stats.DailyId(date(2026, 1, 1), stats.new_daily_id())
    assert a.for_day(date(2026, 1, 1)) is a
    b = a.for_day(date(2026, 1, 2))
    assert b.value != a.value and stats.DAILY_ID_RE.fullmatch(b.value)


@pytest.mark.parametrize("mb,bucket", [(512, "<2G"), (1800, "<2G"), (1990, "2-4G"),
                                       (3900, "2-4G"), (8000, "8G+"), (16384, "8G+")])
def test_ram_buckets(mb, bucket):
    assert stats.ram_bucket(mb) == bucket


# ------------------------------------------------------------------ expand-only


@pytest.mark.parametrize("body,bad", [
    ('op.add_column("t", sa.Column("c", sa.Text(), nullable=True))', False),
    ('op.create_table("t", sa.Column("id", sa.Text()))', False),
    ('op.execute("UPDATE t SET c = 1 WHERE c IS NULL")', False),
    ('op.alter_column("t", "c", nullable=True)', False),
    ('op.alter_column("t", "c", server_default="x")', False),
    ('op.drop_column("t", "c")', True),
    ('op.drop_table("t")', True),
    ('op.drop_index("ix")', True),
    ('op.rename_table("a", "b")', True),
    ('op.alter_column("t", "c", nullable=False)', True),
    ('op.alter_column("t", "c", new_column_name="d")', True),
    ('op.alter_column("t", "c", type_=sa.Integer())', True),
    ('op.execute("ALTER TABLE t DROP COLUMN c")', True),
    ('op.execute(sa.text("delete from t"))', True),
    ('op.execute("ALTER TABLE t ALTER COLUMN c SET NOT NULL")', True),
    ('op.execute(f"TRUNCATE {name}")', True),
    ('op.execute(sql)', True),
    ('op.execute(sql)  # expand-only: reviewed', False),
    ('op.create_index("ux", "t", ["c"], unique=True)', True),
    ('op.create_index("ux", "t", ["c"], unique=True)  # expand-only: reviewed', False),
])
def test_expand_only_rules(body, bad):
    src = ("from alembic import op\nimport sqlalchemy as sa\n"
           f"def upgrade():\n    {body}\n"
           "def downgrade():\n    raise NotImplementedError\n")
    assert bool(check_source("0099_x", src)) is bad


def test_expand_only_needs_a_raising_downgrade():
    src = "def upgrade():\n    pass\ndef downgrade():\n    pass\n"
    assert "downgrade" in check_source("0099_x", src)[0].reason
