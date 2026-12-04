"""``make e2e-restore`` (PLAN M6 acceptance, ARCH §14.2, ADR 0078), with the real app,
vaultd, Postgres, orchestrator, restic and a local S3:

backup -> destroy the fake VPS -> ``selfmcp-install restore`` onto a fresh one -> the vault
unlocks with the **recovery phrase** (the restore) and with the **password** (after a
lock) -> the vault ciphertext, the notes and their git history are intact -> fx-echo is
built again from its source and matches its pin, its state volume came back -> a draft
sent before the backup is not sent again (send ledger) -> a draft pending at backup time
and sent after it is closed by the restore and cannot be approved again -> the snapshot
holds no plain key -> the owner signs in with password + TOTP (the restored app keys) -> a
backup from the restored server works. The provisioner places the backup job.

Needs Docker and SELFMCP_E2E_RESTORE=1 (set by the make target).
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.e2e, pytest.mark.m6,
    pytest.mark.skipif(os.environ.get("SELFMCP_E2E_RESTORE") != "1",
                       reason="set by `make e2e-restore` (needs Docker)"),
]

VAULT_SQL = ("SELECT encode(sha256(coalesce(wrapped_vk, '') || coalesce(wrapped_vk_recovery, "
             "'')), 'hex') FROM vault_meta WHERE wrapped_vk IS NOT NULL")
STATE_FILE = "/var/lib/connector/e2e-restore.json"


def _json(out: str) -> dict[str, Any]:
    return dict(json.loads([ln for ln in out.splitlines() if ln.startswith("{")][-1]))


def test_backup_destroy_restore(tmp_path: Path) -> None:
    import harness_restore as hr

    from selfmcp_installer.restore.flow import RestoreRequest, plan_from_answers

    password = "e2e-" + secrets.token_urlsafe(18)  # throwaway, this run only
    note = f"AI/e2e/restore-{secrets.token_hex(4)}.md"
    sent_key = "draft:" + secrets.token_hex(16)  # idempotency key of a sent draft
    counter = f"counter-{secrets.randbelow(1000) + 1}"  # plain text: no shell quoting
    s3 = None
    try:
        s3 = hr.s3_up(tmp_path)
        backup = hr.s3_target(s3, f"restore-{secrets.token_hex(3)}")
        # ------------------------------------------------------------ the old server
        _, report = hr.fresh_server()
        assert report.unavailable == [], report.to_json()
        hr.backup_job_placed()
        hr.ca_on_bed(s3)
        got = hr.owner_setup(password, backup)
        phrase, restic_pw = got["recovery_phrase"], got["restic_password"]
        totp = got["totp_secret"]
        assert len(phrase.split()) == 24
        # notes with history: three commits through the app's notes repo
        for i in range(3):
            hr.app(f"sh -c 'mkdir -p /data/notes/AI/e2e && echo v{i} > /data/notes/{note} "
                   f"&& git -C /data/notes add -A && git -C /data/notes -c user.name=e2e "
                   f"-c user.email=e2e@example.org commit -qm restore-{i}'")
        history = hr.app("git -C /data/notes log --format=%H").split()
        # a connector with a volume marked backup: true, and state in that volume
        inst = hr.connector("install /opt/e2e/fx-echo.yaml --ns echo --accept-effects")
        assert inst["state"] == "ready", inst
        pin = hr.psql("SELECT artifact_digest FROM connector WHERE id = 'fx-echo'")
        assert pin
        vol = hr.app("selfmcp backup plan --volumes").split()
        assert vol == [f"selfmcp-conn-{inst['instance']}-state:/data/connectors/volumes/"
                       f"{inst['instance']}/state"], vol
        volume = vol[0].split(":")[0]
        hr.sh(f"docker volume create --label selfmcp.role=volume --label selfmcp.prefix="
              f"selfmcp --label selfmcp.instance={inst['instance']} --label "
              f"selfmcp.volume=state {volume} >/dev/null && docker run --rm --user 0 "
              f"--entrypoint sh -v {volume}:/v {hr.APP_IMAGE} -c "
              f"\"echo {counter} > /v/e2e-restore.json && "
              f"chown -R 10001:10001 /v && chmod 0700 /v\"")
        # a draft that went out: its ledger marker
        assert hr.ledger_claim(sent_key) == "claimed"
        # a draft waiting for the owner when the backup runs
        late = hr.draft("create", instance=inst["instance"], text="sent after the backup")
        assert hr.draft("get", draft=late["draft"])["status"] == "pending"
        vault_before = hr.psql(VAULT_SQL)
        assert vault_before
        # the nightly job, as the timer runs it
        hr.sh("/usr/local/sbin/selfmcp-backup backup", timeout=1200)
        status = _json(hr.app("selfmcp backup status"))
        last = status["last_ok_backup"]
        assert last and last["state"] == "ok", status
        assert {"pg_dump", "notes", "outbox_sent", "server_key_wrapped",
                "connector_volumes"} <= set(last["sources"]), last
        hr.sh("/usr/local/sbin/selfmcp-backup check", timeout=1200)
        assert _json(hr.app("selfmcp backup status"))["last_check"]["state"] == "ok"
        # the snapshot holds the wrapped keys only, never a key in plain
        paths = hr.snapshot_paths()
        secret_paths = sorted(p for p in paths if p.startswith("secrets/"))
        assert secret_paths == ["secrets/server.key.wrapped"], secret_paths
        assert not any(p.endswith(".key") for p in paths), paths
        # ... and the draft goes out after the snapshot (ledger marker, then sent)
        assert hr.draft("send", draft=late["draft"]) == {"sent": True}

        # ------------------------------------------------------------ destroy + restore
        cfg, report = hr.fresh_server()  # the old server and every volume on it are gone
        assert report.unavailable == [], report.to_json()
        assert "e2e" not in hr.app("ls /data/notes/AI 2>/dev/null || true")
        plan = plan_from_answers(f"s3:{backup['settings']['endpoint']}/"
                                 f"{backup['settings']['bucket']}/selfmcp",
                                 {"access_key_id": backup["settings"]["access_key_id"]},
                                 backup["secrets"], restic_pw)
        req = RestoreRequest(plan=plan, unlock={"recovery_phrase": phrase},
                             backup_image=hr.BACKUP_IMAGE,
                             backup_archive=hr.bed.image_archive(hr.BACKUP_IMAGE, "backup"),
                             cacert=s3.ca)
        res = asyncio.run(_restore(cfg, req))
        print(json.dumps(res.to_json(), default=str))
        assert res.keys["unlocked_with"] == "recovery_phrase"
        assert res.snapshot and res.volumes == [volume], res.to_json()

        # ------------------------------------------------------------ what came back
        assert hr.psql(VAULT_SQL) == vault_before  # vault ciphertext as it was
        assert hr.app("git -C /data/notes log --format=%H").split() == history
        assert hr.app(f"cat /data/notes/{note}").strip() == "v2"
        conn = {c["instance"]: c for c in res.connectors}
        assert conn[inst["instance"]]["state"] in ("ready", "stopped", "running"), conn
        assert hr.psql("SELECT artifact_digest FROM connector WHERE id = 'fx-echo'") == pin
        assert hr.sh(f"docker run --rm --user 0 --entrypoint cat -v {volume}:/v "
                     f"{hr.APP_IMAGE} /v/e2e-restore.json").strip() == counter
        # the draft sent before the backup cannot go out again
        assert hr.ledger_claim(sent_key) == "already"
        # the draft sent after the snapshot is back as `pending` in the dump, but the
        # restore closed it: approving it again never reaches the upstream
        assert late["draft"] in res.drafts_closed, res.to_json()
        assert hr.draft("get", draft=late["draft"]) == {"status": "failed", "code": "restored"}
        assert hr.draft("approve", draft=late["draft"]) == {"approve": "DraftNotPending"}
        assert hr.psql("SELECT count(*) FROM inbox_item WHERE topic = 'draft.restored'") == "1"
        # the owner's authenticator secret opens with the restored app server key
        assert hr.owner_signs_in(password, totp)
        # the password opens the restored vault too
        unlocked = _json(hr.app("selfmcp backup restore-keys --relock 2>&1",
                                input_=json.dumps({"password": password}).encode()))
        assert unlocked["vault"] == "unlocked" and unlocked["service_ready"], unlocked
        assert unlocked["written"] == []  # the keys were already in place
        # the restored server backs up again with the restored settings and keys (the
        # local S3's private CA is test setup, placed on the new server as on the old)
        hr.ca_on_bed(s3)
        hr.sh("/usr/local/sbin/selfmcp-backup backup", timeout=1200)
        again = _json(hr.app("selfmcp backup status"))["last_ok_backup"]
        assert again and again["id"] != last["id"], again
    finally:
        hr.s3_down(s3)


async def _restore(cfg: Any, req: Any) -> Any:
    """The fresh server is provisioned already (``fresh_server``): run the restore steps
    over the installer's key session, as ``restore.run.restore_host`` does after
    provisioning."""
    from selfmcp_installer.restore.flow import HostRestore
    from selfmcp_installer.ssh import KnownHosts, connect, ensure_keypair

    key = ensure_keypair(cfg.key_path)
    async with await connect(cfg.host, cfg.port, cfg.admin_user,
                             known_hosts=KnownHosts(cfg.known_hosts_path),
                             client_key=key) as remote:
        return await HostRestore(remote, req, deploy_dir=cfg.deploy_dir, log=print).run()
