"""The backup runner image against real restic, real ``pg_dump``/``pg_restore`` 16 and a
local S3 over HTTPS (ADR 0078; ``make test-backup``).

One data dir (a notes git repo with history, the outbox send ledger, the wrapped key, the
setup state, a connector source) and one connector volume owned by the connector uid go
into a snapshot; then a second, fresh data dir and a fresh volume are restored from it,
and a second database is loaded from the dump. Credentials and the restic password reach
the runner on stdin only. Throwaway: its own network, S3 container, volumes and two
databases, all removed at the end.

Needs Docker, the test database and SELFMCP_BACKUP_IMAGE (set by the make target).
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.m6, pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("SELFMCP_BACKUP_IMAGE"),
                       reason="set by `make test-backup` (needs Docker and the runner image)"),
]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
IMAGE = os.environ.get("SELFMCP_BACKUP_IMAGE", "selfmcp-backup:test")
DB_URL = os.environ.get("SELFMCP_TEST_DATABASE_URL", "")


def docker(*args: str, stdin: bytes | None = None, check: bool = True
           ) -> subprocess.CompletedProcess[bytes]:
    res = subprocess.run(["docker", *args], input=stdin, capture_output=True, check=False,
                         timeout=600)
    if check and res.returncode != 0:
        raise AssertionError(f"docker {args[0]}: {res.stderr.decode()[-1500:]}")
    return res


def db_url_in_container(name: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    u = urlsplit(DB_URL)
    netloc = f"{u.username}:{u.password}@host.docker.internal:{u.port or 5432}"
    return urlunsplit(("postgresql", netloc, f"/{name}", "", ""))


def psql(dbname: str, sql: str) -> str:
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    info = conninfo_to_dict(DB_URL)
    info["dbname"] = dbname
    with psycopg.connect(make_conninfo(**info), autocommit=True) as c:
        cur = c.execute(sql)
        return "\n".join("|".join(str(v) for v in row) for row in cur.fetchall()) \
            if cur.description else ""


@pytest.fixture(scope="module")
def bed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    import s3local

    if not DB_URL:
        pytest.skip("SELFMCP_TEST_DATABASE_URL not set")
    run = secrets.token_hex(4)
    net = f"selfmcp-test-backup-{run}"
    # data dirs are named volumes too: restic cannot read files on Docker Desktop's bind
    # mounts (O_NOATIME -> EIO), and a server's data dir is a named volume anyway
    vols = [f"selfmcp-test-backup-{run}-{x}" for x in ("a", "b", "data-a", "data-b")]
    dbs = [f"selfmcp_bkp_{run}_a", f"selfmcp_bkp_{run}_b"]
    work = tmp_path_factory.mktemp("backup")
    docker("network", "create", net)
    s3 = None
    try:
        s3 = s3local.start(f"selfmcp-test-backup-{run}-s3", net, work)
        for v in vols:
            docker("volume", "create", v)
        for d in dbs:
            psql("postgres", f'CREATE DATABASE "{d}"')
        yield {"net": net, "vols": vols, "dbs": dbs, "work": work, "s3": s3, "run": run}
    finally:
        if s3 is not None:
            s3local.stop(s3)
        for v in vols:
            docker("volume", "rm", "-f", v, check=False)
        docker("network", "rm", net, check=False)
        # this run's throwaway databases, incl. the ones a restore kept aside
        with contextlib.suppress(Exception):
            names = psql("postgres", "SELECT datname FROM pg_database WHERE datname LIKE "
                         f"'selfmcp_bkp_{run}_%'").split()
            for d in {*dbs, *names}:
                with contextlib.suppress(Exception):
                    psql("postgres", f'DROP DATABASE IF EXISTS "{d}" WITH (FORCE)')


def runner(bed: dict[str, Any], data: str, args: list[str], *, plan: dict[str, Any] | None,
           db: str | None = None, mounts: dict[str, str] | None = None) -> dict[str, Any]:
    argv = ["run", "--rm", "-i", "--network", bed["net"],
            "--add-host", "host.docker.internal:host-gateway",
            "-v", f"{data}:/data", "-v", f"{bed['s3'].ca}:/ca.pem:ro",
            "-e", "SELFMCP_BACKUP_CACERT=/ca.pem"]
    if db:
        argv += ["-e", f"SELFMCP_BACKUP_PG_URL={db_url_in_container(db)}"]
    for vol, target in (mounts or {}).items():
        argv += ["-v", f"{vol}:{target}"]
    res = docker(*argv, IMAGE, *args, stdin=json.dumps(plan).encode() if plan else b"",
                 check=False)
    out = res.stdout.decode().strip().splitlines()
    assert out, res.stderr.decode()[-1500:]
    body = dict(json.loads(out[-1]))
    body["_code"], body["_log"] = res.returncode, res.stderr.decode()
    return body


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def to_volume(src: Path, volume: str) -> None:
    cid = docker("create", "-v", f"{volume}:/data", "alpine", "true").stdout.decode().strip()
    try:
        docker("cp", f"{src}/.", f"{cid}:/data")
    finally:
        docker("rm", cid, check=False)


def from_volume(volume: str, out: Path) -> Path:
    cid = docker("create", "-v", f"{volume}:/data", "alpine", "true").stdout.decode().strip()
    try:
        docker("cp", f"{cid}:/data/.", str(out))
    finally:
        docker("rm", cid, check=False)
    return out


def seed(data: Path) -> None:
    notes = data / "notes"
    notes.mkdir(parents=True)
    git(notes, "init", "-q", "-b", "main")
    for i in range(3):
        (notes / "inbox.md").write_text(f"note version {i}\n")
        git(notes, "add", "-A")
        git(notes, "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm",
            f"edit {i}")
    (data / "outbox" / "sent" / "7f").mkdir(parents=True)
    (data / "outbox" / "sent" / "7f" / ("7f" + secrets.token_hex(31))).write_bytes(b"")
    (data / "secrets").mkdir()
    (data / "secrets" / "server.key").write_bytes(os.urandom(32))
    (data / "secrets" / "server.key.wrapped").write_bytes(b"skw1" + os.urandom(64))
    (data / "setup").mkdir()
    (data / "setup" / "state.json").write_text('{"version": 1}')
    (data / "connectors" / "sources").mkdir(parents=True)
    (data / "connectors" / "sources" / "fx.tar.gz").write_bytes(os.urandom(256))


def test_backup_check_and_restore_round_trip(bed: dict[str, Any]) -> None:
    work, s3 = bed["work"], bed["s3"]
    vol_a, vol_b, data_a, data_b = bed["vols"]
    db_a, db_b = bed["dbs"]
    psql(db_a, "CREATE TABLE notes_meta (id int primary key, title text); "
               "INSERT INTO notes_meta VALUES (1, 'one'), (2, 'two')")
    # a partitioned table, as tool_call: pg_restore --clean cannot drop its inherited keys
    # in a database that has them already (the fresh host's migrations made them)
    part = ("CREATE TABLE tool_call (id int, at date, PRIMARY KEY (id, at)) PARTITION BY "
            "RANGE (at); CREATE TABLE tool_call_y2027m03 PARTITION OF tool_call FOR VALUES "
            "FROM ('2027-03-01') TO ('2027-04-01')")
    psql(db_a, part)
    psql(db_a, "INSERT INTO tool_call VALUES (1, '2027-03-02')")
    psql(db_b, part)
    psql(db_b, "CREATE TABLE fresh_only (x int); INSERT INTO fresh_only VALUES (42)")
    # the connector volume: a file owned by the connector uid
    docker("run", "--rm", "-v", f"{vol_a}:/v", "alpine", "sh", "-c",
           "echo '{\"counter\": 7}' > /v/echo-state.json && chown -R 10001:10001 /v "
           "&& chmod 0700 /v")
    seed(work / "seed-a")
    to_volume(work / "seed-a", data_a)
    plan: dict[str, Any] = {
        "v": 1, **s3.target(f"bkp-{bed['run']}"),
        "restic_password": secrets.token_urlsafe(32), "files_opt_in": False,
        "volumes": [{"instance": "u_echo", "name": "state", "volume": vol_a}],
        "app_version": "0.1.0.dev0", "migration_head": "0010_m6_ops_history"}
    mount = {vol_a: "/data/connectors/volumes/u_echo/state"}

    first = runner(bed, data_a, ["backup"], plan=plan, db=db_a, mounts=mount)
    assert first["_code"] == 0 and first["state"] == "ok", (first["error"], first["_log"])
    assert {"pg_dump", "notes", "outbox_sent", "server_key_wrapped",
            "connector_volumes"} <= set(first["sources"])
    second = runner(bed, data_a, ["backup"], plan=plan, db=db_a, mounts=mount)
    assert second["state"] == "ok" and second["snapshot_id"] != first["snapshot_id"]
    snaps = runner(bed, data_a, ["snapshots"], plan=plan)["snapshots"]
    # --keep-daily 7 keeps one snapshot per day: the second run forgot the first
    assert [x["id"] for x in snaps] == [second["snapshot_id"]]
    assert snaps[-1]["head"] == "0010_m6_ops_history"
    assert runner(bed, data_a, ["check"], plan=plan)["state"] == "ok"
    listed = runner(bed, data_a, ["ls"], plan=plan)
    assert listed["snapshot"] == second["snapshot_id"]
    assert "secrets/server.key.wrapped" in listed["paths"] and "backup/db.dump" in listed[
        "paths"], listed["paths"][:20]
    assert not [p for p in listed["paths"] if p.startswith("secrets/") and p.endswith(".key")]
    # nothing secret on a command line: the secrets were only on stdin
    for secret in (plan["restic_password"], plan["secrets"]["secret_access_key"]):
        assert secret not in json.dumps(first) and secret not in first["_log"]
    # a wrong restic password is a failed, scrubbed run
    bad = runner(bed, data_a, ["backup"], plan={**plan, "restic_password": "x" * 20},
                 db=db_a, mounts=mount)
    assert bad["_code"] == 1 and bad["state"] == "failed"

    # ---- a fresh host: empty data dir, a new empty volume, an empty database
    (work / "seed-b" / "notes").mkdir(parents=True)
    (work / "seed-b" / "notes" / "welcome.md").write_text("made by the new stack\n")
    to_volume(work / "seed-b", data_b)
    fetched = runner(bed, data_b, ["restore-fetch"], plan={**plan, "volumes": []})
    assert fetched["_code"] == 0, (fetched.get("error"), fetched["_log"][-800:])
    assert fetched["snapshot"] == second["snapshot_id"]
    assert fetched["volumes"] == [{"instance": "u_echo", "name": "state", "volume": vol_a,
                                   "size_mb": 100}]
    placed = runner(bed, data_b, ["restore-files"], plan=None)
    assert {"notes", "outbox_sent", "server_key_wrapped", "setup"} <= set(placed["placed"])
    filled = runner(bed, data_b, ["restore-volumes"], plan=None,
                    mounts={vol_b: "/vols/u_echo/state"})
    assert filled["volumes"] == [vol_a], filled
    restored_db = runner(bed, data_b, ["restore-db"], plan=None, db=db_b)
    assert restored_db.get("database") == "restored", restored_db
    kept = restored_db["previous_kept_as"]
    assert kept.startswith(f"{db_b}_pre_restore_")
    assert psql(kept, "SELECT x FROM fresh_only") == "42"  # the fresh DB is kept, not dropped
    assert psql(db_b, "SELECT id FROM tool_call") == "1"

    got = from_volume(data_b, work / "got-b")
    assert git(got / "notes", "log", "--format=%s") == "edit 2\nedit 1\nedit 0"
    assert (got / "notes" / "inbox.md").read_text() == "note version 2\n"
    assert len(list((got / "outbox" / "sent").rglob("7f*"))) == 2  # dir + marker
    assert (got / "secrets" / "server.key.wrapped").read_bytes() == (
        work / "seed-a" / "secrets" / "server.key.wrapped").read_bytes()
    assert not (got / "secrets" / "server.key").exists()  # never in a backup
    aside = list(got.glob(".pre-restore-*/notes/welcome.md"))
    assert aside and aside[0].read_text() == "made by the new stack\n"
    st = docker("run", "--rm", "-v", f"{vol_b}:/v", "alpine", "sh", "-c",
                "stat -c '%u %a' /v /v/echo-state.json && cat /v/echo-state.json")
    lines = st.stdout.decode().split("\n")
    assert lines[0] == "10001 700" and lines[1].startswith("10001 ")
    assert json.loads(lines[2]) == {"counter": 7}
    assert psql(db_b, "SELECT id, title FROM notes_meta ORDER BY id") == "1|one\n2|two"
