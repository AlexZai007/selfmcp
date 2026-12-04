"""``selfmcp export`` → ``selfmcp import`` against real Postgres: devices move, tokens never
do, vault rows move as ciphertext, notes keep their history, the target's own rows go
aside (ADR 0074 #5, ADR 0075)."""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from selfmcp_core.contracts.bundle import NEVER_EXPORTED, BundleError
from selfmcp_core.settings import Settings
from selfmcp_server.ops.export import dbcopy, service

pytestmark = [pytest.mark.m6, pytest.mark.integration]

FAST_KDF = {"name": "argon2id", "time_cost": 1, "memory_kib": 8192, "parallelism": 1}


def _new_db() -> str:
    from selfmcp_core.db import migrate
    from selfmcp_core.testing.plugin import _admin_url

    admin = Settings(database_url=_admin_url())  # type: ignore[arg-type]
    base = admin.libpq_conninfo()
    name = f"selfmcp_test_exp_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = base.rsplit("/", 1)[0] + "/" + name
    migrate.upgrade(Settings(database_url=url))  # type: ignore[arg-type]
    return url


def _drop(url: str) -> None:
    base, name = url.rsplit("/", 1)
    with psycopg.connect(base + "/postgres", autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def dbs() -> Iterator[tuple[str, str]]:
    a, b = _new_db(), _new_db()
    try:
        yield a, b
    finally:
        _drop(a)
        _drop(b)


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True,
                          capture_output=True, text=True).stdout


def _builtin_rows(conn: psycopg.Connection[Any]) -> None:
    """What a fresh install makes by itself: built-in upstreams with serial catalog ids."""
    conn.execute("INSERT INTO upstream (id, ns, kind) VALUES ('builtin_notes', 'notes', "
                 "'builtin'), ('builtin_events', 'events', 'builtin')")
    conn.execute("INSERT INTO settings (key, value_json) VALUES ('notes.index_marker', "
                 "'{\"marker\": \"x\"}')")


def _seed_source(url: str, data: Path, phrase: str, password: str) -> dict[str, Any]:
    from selfmcp_core.contracts.approvals import b64url
    from selfmcp_vaultd import crypto as vcrypto

    vk = os.urandom(32)
    params = vcrypto.KdfParams(memory_kib=8192, time_cost=1)
    salt = os.urandom(16)
    kdf = {**params.to_json(), "salt": b64url(salt)}
    with psycopg.connect(url) as conn:
        _builtin_rows(conn)
        conn.execute("INSERT INTO owner (login, pw_hash) VALUES ('owner', 'x')")
        dev = conn.execute("INSERT INTO device (principal_id, name, kind, approved_by) "
                           "VALUES ('owner', 'laptop', 'computer', 'owner') RETURNING id"
                           ).fetchone()
        assert dev
        conn.execute("INSERT INTO device_fact (device_id, key, value, source) VALUES "
                     "(%s, 'os', 'macos', 'helper')", (dev[0],))
        oc = conn.execute("INSERT INTO oauth_client (client_id, kind) VALUES ('c1', 'cimd') "
                          "RETURNING id").fetchone()
        assert oc
        cc = conn.execute("INSERT INTO client_connection (oauth_client_id, label, family, "
                          "mode, device_id) VALUES (%s, 'cc', 'claude-code', 'compact', %s) "
                          "RETURNING id", (oc[0], dev[0])).fetchone()
        assert cc
        conn.execute("INSERT INTO token (hash, kind, client_connection_id, resource, "
                     "expires_at) VALUES (%s, 'access', %s, 'r', now() + interval '1 day')",
                     (os.urandom(32), cc[0]))
        conn.execute("INSERT INTO vault_meta (id, kdf_params, wrapped_vk, wrapped_vk_recovery)"
                     " VALUES (1, %s, %s, %s)", (
                         json.dumps(kdf),
                         vcrypto.seal(vcrypto.password_kek(password, salt, params), vk,
                                      b"vk|password"),
                         vcrypto.seal(vcrypto.recovery_key(phrase), vk, b"vk|recovery")))
        conn.execute("INSERT INTO settings (key, value_json) VALUES ('public_url', '\"x\"'), "
                     "('maintenance', '{}'), ('panel.theme', '\"dark\"')")
        conn.execute("INSERT INTO file (id, mime, size, sha256, path, saved) VALUES "
                     "('f1', 'text/plain', 5, 'x', 'files/a/keep.txt', true), "
                     "('f2', 'text/plain', 5, 'x', 'files/a/drop.txt', false)")
    (data / "files" / "a").mkdir(parents=True)
    (data / "files" / "a" / "keep.txt").write_text("keep!")
    (data / "files" / "a" / "drop.txt").write_text("drop!")
    (data / "skills" / "s1").mkdir(parents=True)
    (data / "skills" / "s1" / "SKILL.md").write_text("# skill\n")
    (data / "outbox" / "sent").mkdir(parents=True)
    (data / "outbox" / "sent" / "d1").write_text("sent")
    (data / "secrets").mkdir(parents=True)
    (data / "secrets" / "outbox.key").write_bytes(os.urandom(32))
    (data / "secrets" / "local-token").write_text("never moves")
    (data / "secrets" / "server.key.wrapped").write_bytes(b"SKW1" + os.urandom(80))
    _mark_wrapped_fresh(data)
    (data / "setup").mkdir()
    (data / "setup" / "state.json").write_text(json.dumps({"statistics": False}))
    notes = data / "notes"
    notes.mkdir()
    _git(notes, "init", "-q", "-b", "main")
    for i in range(3):
        (notes / f"n{i}.md").write_text(f"note {i}\n")
        _git(notes, "add", "-A")
        _git(notes, "commit", "-q", "-m", f"c{i}")
    return {"device": dev[0], "head": _git(notes, "rev-parse", "HEAD").strip()}


def _mark_wrapped_fresh(data: Path) -> None:
    """What `selfmcp backup wrap-keys` / `restore-keys` record: the wrapped file holds
    today's key set (ADR 0079 #2)."""
    from selfmcp_server.ops.backup import keys

    sd = data / "secrets"
    (sd / keys.WRAPPED_FP).write_text(keys.fingerprint(keys.collect_app_keys(sd)) + "\n")


def _members(path: Path, phrase: str) -> list[str]:
    import tarfile

    from selfmcp_server.ops.export import archive

    with path.open("rb") as fh:
        header = archive.read_header(fh)
        reader = archive.ArchiveReader(fh, header, archive.open_slots(header, phrase=phrase))
        with tarfile.open(fileobj=reader, mode="r|gz") as tar:  # type: ignore[call-overload]
            return [ti.name for ti in tar]


def _settings(url: str, data: Path, mode: str) -> Settings:
    return Settings(env="test", mode=mode, database_url=url,  # type: ignore[arg-type]
                    data_dir=data, log_json=False)


def _prep_target(url: str, data: Path) -> None:
    with psycopg.connect(url) as conn:
        _builtin_rows(conn)
        conn.execute("INSERT INTO vault_meta (id) VALUES (1)")
    notes = data / "notes"
    notes.mkdir(parents=True)
    _git(notes, "init", "-q", "-b", "main")
    _git(notes, "commit", "-q", "--allow-empty", "-m", "init")
    (data / "secrets").mkdir()
    (data / "secrets" / "outbox.key").write_bytes(b"t" * 32)


def test_local_to_cloud_and_back(dbs: tuple[str, str], tmp_path: Path) -> None:
    from selfmcp_vaultd.crypto import new_recovery_phrase

    a_url, b_url = dbs
    phrase, password = new_recovery_phrase(), "owner vault password"
    a_data, b_data = tmp_path / "a", tmp_path / "b"
    seeded = _seed_source(a_url, a_data, phrase, password)
    _prep_target(b_url, b_data)
    out = tmp_path / "move.selfmcp"
    res = service.export_archive(_settings(a_url, a_data, "local"), out, phrase=phrase,
                                 password=password, password_kdf=FAST_KDF)
    assert out.stat().st_mode & 0o777 == 0o600
    assert res.device_count == 1 and res.password_slot and res.server_key == "wrapped"
    assert not set(res.tables) & NEVER_EXPORTED
    blob = out.read_bytes()
    assert b"note 1" not in blob and b"keep!" not in blob and b"laptop" not in blob

    imp = service.import_archive(_settings(b_url, b_data, "cloud"), out, password=password)
    assert imp.source_mode == "local"
    assert imp.steps == ["fetch", "verify", "stop", "files", "database", "migrate"]
    assert imp.remaining[0] == "vault_unlock"
    with psycopg.connect(b_url) as conn:
        assert conn.execute("SELECT id, name FROM device").fetchall() == [
            (seeded["device"], "laptop")]
        assert conn.execute("SELECT value FROM device_fact").fetchall() == [("macos",)]
        for t in ("token", "client_connection", "oauth_client"):
            assert conn.execute(f"SELECT count(*) FROM {t}").fetchone() == (0,), t
        assert conn.execute("SELECT count(*) FROM owner").fetchone() == (1,)
        assert conn.execute("SELECT wrapped_vk IS NOT NULL FROM vault_meta").fetchone() == (
            True,)
        keys = {r[0] for r in conn.execute("SELECT key FROM settings").fetchall()}
        assert "panel.theme" in keys
        assert not keys & {"public_url", "maintenance", "notes.index_marker"}
        assert conn.execute("SELECT id FROM file").fetchall() == [("f1",)]
        assert {r[0] for r in conn.execute("SELECT ns FROM upstream").fetchall()} == {
            "notes", "events"}
    # notes with history, files, secrets
    assert _git(b_data / "notes", "rev-parse", "HEAD").strip() == seeded["head"]
    assert len(_git(b_data / "notes", "log", "--oneline").splitlines()) == 3
    assert _git(b_data / "notes", "remote").strip() == ""
    assert (b_data / "files" / "a" / "keep.txt").read_text() == "keep!"
    assert not (b_data / "files" / "a" / "drop.txt").exists()
    assert (b_data / "skills" / "s1" / "SKILL.md").exists()
    assert (b_data / "outbox" / "sent" / "d1").read_text() == "sent"
    # with a vault no key file travels in plain: only the VK-wrapped set (ADR 0080 #1);
    # the target keeps its own until `selfmcp backup restore-keys` installs A's
    names = _members(out, phrase)
    assert not [n for n in names if n.startswith("secrets/") and
                n != "secrets/server.key.wrapped" and not n.endswith("/")], names
    assert (b_data / "secrets" / "outbox.key").read_bytes() == b"t" * 32
    assert not (b_data / "secrets" / "local-token").exists()
    # A's opt-out came along; B's wizard had not asked (ADR 0080 #7)
    assert imp.statistics is False
    assert json.loads((b_data / "setup" / "state.json").read_text())["statistics"] is False
    assert imp.server_key == "placed"  # for `selfmcp backup restore-keys` (ADR 0078)
    assert (b_data / "secrets" / "server.key.wrapped").read_bytes() == (
        a_data / "secrets" / "server.key.wrapped").read_bytes()
    # what the target had is aside, not deleted
    aside = imp.aside
    assert aside is not None
    assert (aside / "notes" / ".git").is_dir()
    assert (aside / "db" / "vault_meta.copy").exists()
    assert not list((b_data / "tmp").iterdir())

    # back: the imported server is no longer fresh, so a second import is refused
    with pytest.raises(dbcopy.NotFresh):
        service.import_archive(_settings(b_url, b_data, "cloud"), out, phrase=phrase)
    # what `restore-keys` does on B: A's keys installed from the wrapped set
    (b_data / "secrets" / "outbox.key").write_bytes((a_data / "secrets" / "outbox.key"
                                                     ).read_bytes())
    _mark_wrapped_fresh(b_data)
    out2 = tmp_path / "back.selfmcp"
    service.export_archive(_settings(b_url, b_data, "cloud"), out2, phrase=phrase)
    c_url = _new_db()
    try:
        c_data = tmp_path / "c"
        _prep_target(c_url, c_data)
        imp2 = service.import_archive(_settings(c_url, c_data, "local"), out2, phrase=phrase)
        assert imp2.source_mode == "cloud"
        with psycopg.connect(c_url) as conn:
            assert conn.execute("SELECT name FROM device").fetchall() == [("laptop",)]
            assert conn.execute("SELECT count(*) FROM token").fetchone() == (0,)
        assert _git(c_data / "notes", "rev-parse", "HEAD").strip() == seeded["head"]
    finally:
        _drop(c_url)


def test_wrong_phrase_for_this_vault_is_refused(dbs: tuple[str, str], tmp_path: Path) -> None:
    from selfmcp_vaultd.crypto import new_recovery_phrase

    a_url, _ = dbs
    phrase = new_recovery_phrase()
    _seed_source(a_url, tmp_path / "a", phrase, "owner vault password")
    with pytest.raises(BundleError, match="does not open"):
        service.export_archive(_settings(a_url, tmp_path / "a", "local"),
                               tmp_path / "x.selfmcp", phrase=new_recovery_phrase())
    with pytest.raises(BundleError, match="does not open"):
        service.export_archive(_settings(a_url, tmp_path / "a", "local"),
                               tmp_path / "x.selfmcp", phrase=phrase, password="not it at all")
    assert not (tmp_path / "x.selfmcp").exists()


def test_newer_archive_and_unclassified_table(dbs: tuple[str, str], tmp_path: Path) -> None:
    from selfmcp_vaultd.crypto import new_recovery_phrase

    a_url, b_url = dbs
    phrase = new_recovery_phrase()
    _seed_source(a_url, tmp_path / "a", phrase, "owner vault password")
    _prep_target(b_url, tmp_path / "b")
    out = tmp_path / "m.selfmcp"
    service.export_archive(_settings(a_url, tmp_path / "a", "local"), out, phrase=phrase)
    with psycopg.connect(b_url) as conn:
        conn.execute("UPDATE alembic_version SET version_num = '0009_m5_setup_api'")
    with pytest.raises(dbcopy.NewerHead):
        service.import_archive(_settings(b_url, tmp_path / "b", "cloud"), out, phrase=phrase)
    with psycopg.connect(a_url) as conn:
        conn.execute("CREATE TABLE brand_new_feature (id int primary key)")
    with pytest.raises(BundleError, match="brand_new_feature"):
        service.export_archive(_settings(a_url, tmp_path / "a", "local"),
                               tmp_path / "n.selfmcp", phrase=phrase)


def test_vault_server_needs_fresh_wrapped_keys(dbs: tuple[str, str], tmp_path: Path) -> None:
    """Missing or stale wrapped keys refuse the export (ADR 0080 #1, #8)."""
    from selfmcp_vaultd.crypto import new_recovery_phrase

    a_url, _ = dbs
    phrase, a = new_recovery_phrase(), tmp_path / "a"
    _seed_source(a_url, a, phrase, "owner vault password")
    (a / "secrets" / "files.key").write_bytes(os.urandom(32))  # made after the last wrap
    with pytest.raises(BundleError, match="wrap-keys"):
        service.export_archive(_settings(a_url, a, "local"), tmp_path / "x.selfmcp",
                               phrase=phrase)
    (a / "secrets" / "server.key.wrapped").rename(tmp_path / "kept")
    with pytest.raises(BundleError, match="no wrapped server keys"):
        service.export_archive(_settings(a_url, a, "local"), tmp_path / "x.selfmcp",
                               phrase=phrase)
    assert not (tmp_path / "x.selfmcp").exists()


def test_no_vault_carries_app_keys(dbs: tuple[str, str], tmp_path: Path) -> None:
    """No VK exists without a vault: the key files travel inside the archive only."""
    from selfmcp_vaultd.crypto import new_recovery_phrase

    a_url, b_url = dbs
    phrase, a, b = new_recovery_phrase(), tmp_path / "a", tmp_path / "b"
    _seed_source(a_url, a, phrase, "owner vault password")
    with psycopg.connect(a_url) as conn:
        conn.execute("UPDATE vault_meta SET wrapped_vk = NULL, wrapped_vk_recovery = NULL")
    _prep_target(b_url, b)
    out = tmp_path / "m.selfmcp"
    res = service.export_archive(_settings(a_url, a, "local"), out, phrase=phrase)
    assert res.server_key == "absent"
    assert "secrets/keys/outbox.key" in _members(out, phrase)
    imp = service.import_archive(_settings(b_url, b, "cloud"), out, phrase=phrase)
    assert imp.server_key == "absent"
    assert (b / "secrets" / "outbox.key").read_bytes() == (
        a / "secrets" / "outbox.key").read_bytes()
    assert imp.aside is not None
    assert (imp.aside / "secrets" / "outbox.key").read_bytes() == b"t" * 32


def test_vault_without_phrase_wrap_needs_the_password(dbs: tuple[str, str],
                                                      tmp_path: Path) -> None:
    from selfmcp_vaultd.crypto import new_recovery_phrase

    a_url, _ = dbs
    phrase, a = new_recovery_phrase(), tmp_path / "a"
    _seed_source(a_url, a, phrase, "owner vault password")
    with psycopg.connect(a_url) as conn:
        conn.execute("UPDATE vault_meta SET wrapped_vk_recovery = NULL")
    with pytest.raises(BundleError, match="no recovery-phrase wrap"):
        service.export_archive(_settings(a_url, a, "local"), tmp_path / "x.selfmcp",
                               phrase=phrase)
    res = service.export_archive(_settings(a_url, a, "local"), tmp_path / "x.selfmcp",
                                 phrase=phrase, password="owner vault password",
                                 password_kdf=FAST_KDF)
    assert res.password_slot


def test_open_drafts_are_closed_on_import(dbs: tuple[str, str], tmp_path: Path) -> None:
    """A draft pending on the old server is closed on the new one, with an Inbox notice;
    a sent one stays sent (ADR 0080 #4)."""
    from selfmcp_vaultd.crypto import new_recovery_phrase

    a_url, b_url = dbs
    phrase, a, b = new_recovery_phrase(), tmp_path / "a", tmp_path / "b"
    _seed_source(a_url, a, phrase, "owner vault password")
    with psycopg.connect(a_url) as conn:
        cat = conn.execute("INSERT INTO tool_catalog (upstream_id, name, exposed_name, def_hash) "
                           "VALUES ('builtin_events', 'send', 'events_send', 'h') RETURNING id"
                           ).fetchone()
        assert cat
        for did, status in (("d_pending", "pending"), ("d_sending", "sending"),
                            ("d_sent", "sent")):
            conn.execute("INSERT INTO outbox (id, catalog_id, args_ciphertext, status, "
                         "idempotency_key, expires_at, title) VALUES (%s, %s, %s, %s, %s, "
                         "now() + interval '1 day', 't')",
                         (did, cat[0], b"x", status, f"k-{did}"))
    _prep_target(b_url, b)
    out = tmp_path / "m.selfmcp"
    service.export_archive(_settings(a_url, a, "local"), out, phrase=phrase)
    imp = service.import_archive(_settings(b_url, b, "cloud"), out, phrase=phrase)
    assert sorted(imp.drafts_closed) == ["d_pending", "d_sending"]
    with psycopg.connect(b_url) as conn:
        rows = dict(conn.execute("SELECT id, status FROM outbox").fetchall())
        assert rows == {"d_pending": "failed", "d_sending": "failed", "d_sent": "sent"}
        code = conn.execute("SELECT result_json->>'code' FROM outbox WHERE id = 'd_pending'"
                            ).fetchone()
        assert code == ("restored",)
        notices = conn.execute("SELECT topic, body_json->>'draft_id' FROM inbox_item "
                               "ORDER BY 2").fetchall()
        assert notices == [("draft.restored", "d_pending"), ("draft.restored", "d_sending")]


def test_failed_load_puts_the_target_back(dbs: tuple[str, str], tmp_path: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """A failure after the files step moves everything back (ADR 0080 #3)."""
    from selfmcp_vaultd.crypto import new_recovery_phrase

    a_url, b_url = dbs
    phrase, a, b = new_recovery_phrase(), tmp_path / "a", tmp_path / "b"
    _seed_source(a_url, a, phrase, "owner vault password")
    _prep_target(b_url, b)
    (b / "skills" / "mine").mkdir(parents=True)
    (b / "skills" / "mine" / "SKILL.md").write_text("target's own\n")
    head_b = _git(b / "notes", "rev-parse", "HEAD").strip()
    out = tmp_path / "m.selfmcp"
    service.export_archive(_settings(a_url, a, "local"), out, phrase=phrase)

    def boom(*args: Any, **kw: Any) -> dict[str, int]:
        raise BundleError("simulated load failure")

    monkeypatch.setattr(dbcopy, "load", boom)
    with pytest.raises(BundleError, match="simulated"):
        service.import_archive(_settings(b_url, b, "cloud"), out, phrase=phrase)
    assert _git(b / "notes", "rev-parse", "HEAD").strip() == head_b
    assert (b / "skills" / "mine" / "SKILL.md").read_text() == "target's own\n"
    assert not (b / "skills" / "s1").exists()
    assert not (b / "files" / "a" / "keep.txt").exists()
    assert not (b / "secrets" / "server.key.wrapped").exists()
    assert (b / "secrets" / "outbox.key").read_bytes() == b"t" * 32
    with psycopg.connect(b_url) as conn:
        assert conn.execute("SELECT count(*) FROM owner").fetchone() == (0,)
    assert not list((b / "tmp").iterdir())


def test_incompatible_target_is_refused_before_any_file(dbs: tuple[str, str],
                                                        tmp_path: Path) -> None:
    from selfmcp_vaultd.crypto import new_recovery_phrase

    a_url, b_url = dbs
    phrase, a, b = new_recovery_phrase(), tmp_path / "a", tmp_path / "b"
    _seed_source(a_url, a, phrase, "owner vault password")
    with psycopg.connect(a_url) as conn:
        conn.execute("ALTER TABLE device ADD COLUMN later_feature text")
    _prep_target(b_url, b)
    head_b = _git(b / "notes", "rev-parse", "HEAD").strip()
    out = tmp_path / "m.selfmcp"
    service.export_archive(_settings(a_url, a, "local"), out, phrase=phrase)
    with pytest.raises(dbcopy.NewerHead, match="later_feature"):
        service.import_archive(_settings(b_url, b, "cloud"), out, phrase=phrase)
    assert _git(b / "notes", "rev-parse", "HEAD").strip() == head_b
    assert not (b / ASIDE).exists()


ASIDE = service.ASIDE_DIR


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_staging_is_owner_only(dbs: tuple[str, str], tmp_path: Path,
                               monkeypatch: pytest.MonkeyPatch) -> None:
    """Plain copies (database dump, notes bundle, keys) wait in staging until the archive
    is sealed: the staging folder is 0700 and every file 0600 even under umask 0."""
    from selfmcp_vaultd.crypto import new_recovery_phrase

    a_url, b_url = dbs
    phrase, a, b = new_recovery_phrase(), tmp_path / "a", tmp_path / "b"
    _seed_source(a_url, a, phrase, "owner vault password")
    _prep_target(b_url, b)
    seen: dict[str, tuple[int, int]] = {}  # name -> (mode, expected)

    def modes(root: Path) -> None:
        for p in [root, *root.rglob("*")]:
            seen[f"{root.name.split('-')[0]}:{p.relative_to(root).as_posix()}"] = (
                p.stat().st_mode & 0o777, 0o700 if p == root else 0o600)
            if p.is_dir() and p != root:
                del seen[f"{root.name.split('-')[0]}:{p.relative_to(root).as_posix()}"]

    real_slots, real_extract = service.archive.make_slots, service._extract

    def slots(*args: Any, **kw: Any) -> Any:  # called once staging is complete
        modes(next((a / "tmp").glob("export-*")))
        return real_slots(*args, **kw)

    def extract(src: Any, staging: Path) -> Any:
        manifest = real_extract(src, staging)
        modes(staging)
        return manifest

    monkeypatch.setattr(service.archive, "make_slots", slots)
    monkeypatch.setattr(service, "_extract", extract)
    old = os.umask(0)
    try:
        out = tmp_path / "m.selfmcp"
        service.export_archive(_settings(a_url, a, "local"), out, phrase=phrase)
        service.import_archive(_settings(b_url, b, "cloud"), out, phrase=phrase)
    finally:
        os.umask(old)
    assert seen["export:."][0] == seen["import:."][0] == 0o700
    assert any(k.startswith("export:db/") for k in seen)
    assert any(k.startswith("import:") and k.endswith(".bundle") for k in seen)
    bad = {k: oct(got) for k, (got, want) in seen.items() if got != want}
    assert not bad, bad
