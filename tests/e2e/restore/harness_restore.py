"""Bed for ``make e2e-restore`` (PLAN M6, ADR 0078): a fake VPS of its own (project
``selfmcp-e2erestore``, own ports and state dir) provisioned by the installer with vaultd
and connectors, and a local S3 (Versity S3 Gateway over HTTPS, certificate and keys made
at run time) on a network of its own that outlives the bed, so the backup survives when
the server is destroyed. Never touches another bed or stack; the S3 container and its
network are removed at the end, the bed is recreated from scratch at the start.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "build" / "e2e-restore"
BED_PROJECT = os.environ.get("E2E_RESTORE_BED", "selfmcp-e2erestore")
BED_ENV = {
    "FAKEVPS_PROJECT": BED_PROJECT, "FAKEVPS_STATE": str(STATE / "bed"),
    "FAKEVPS_SSH_PORT": os.environ.get("E2E_RESTORE_SSH_PORT", "2282"),
    "FAKEVPS_HTTP_PORT": os.environ.get("E2E_RESTORE_HTTP_PORT", "8148"),
    "FAKEVPS_HTTPS_PORT": os.environ.get("E2E_RESTORE_HTTPS_PORT", "8503"),
    "FAKEVPS_PEBBLE_MGMT_PORT": os.environ.get("E2E_RESTORE_PEBBLE_PORT", "15050"),
}
os.environ.update(BED_ENV)  # before the fake VPS harness reads them
sys.path.insert(0, str(ROOT / "tests" / "fake_vps"))
sys.path.insert(0, str(ROOT / "tests" / "integration" / "backup"))
import harness as bed  # noqa: E402
import s3local  # noqa: E402

APP_IMAGE = os.environ.get("SELFMCP_APP_IMAGE", "selfmcp-app:e2erestore")
VAULTD_IMAGE = os.environ.get("SELFMCP_VAULTD_IMAGE", "selfmcp-vaultd:e2erestore")
BACKUP_IMAGE = os.environ.get("SELFMCP_BACKUP_IMAGE", "selfmcp-backup:e2erestore")
S3_NET = f"{BED_PROJECT}-s3"
S3_SUBNET, S3_IP = "10.215.121.0/24", "10.215.121.10"
S3_PORT = s3local.PORT


def run(argv: list[str], *, input_: bytes | None = None, timeout: float = 900,
        check: bool = True) -> str:
    res = subprocess.run(argv, capture_output=True, timeout=timeout, check=False,
                         input=input_)
    out = res.stdout.decode("utf-8", "replace")
    if check and res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace")
        raise RuntimeError(f"{' '.join(argv[:5])}... exited {res.returncode}: "
                           f"{(out + err)[-3000:]}")
    return out


def container() -> str:
    return f"{BED_PROJECT}-fakevps-1"


def sh(cmd: str, *, input_: bytes | None = None, timeout: float = 900,
       check: bool = True) -> str:
    """A shell command as root on the bed, in the deployed stack's folder."""
    return run(["docker", "exec", "-i", container(), "sh", "-c", f"cd /opt/selfmcp && {cmd}"],
               input_=input_, timeout=timeout, check=check)


def compose(args: str, **kw: Any) -> str:
    return sh(f"docker compose {args}", **kw)


def app(args: str, **kw: Any) -> str:
    return compose(f"exec -T app {args}", **kw)


def psql(sql: str) -> str:
    return compose(f"exec -T postgres psql -U selfmcp -d selfmcp -tAc {shlex.quote(sql)}"
                   ).strip()


def s3_up(workdir: Path) -> s3local.LocalS3:
    run(["docker", "rm", "-f", f"{BED_PROJECT}-s3"], check=False)
    _s3_net_rm()
    run(["docker", "network", "create", "--subnet", S3_SUBNET, S3_NET])
    return s3local.start(f"{BED_PROJECT}-s3", S3_NET, workdir, ip=S3_IP)


def s3_down(s3: s3local.LocalS3 | None) -> None:
    if s3 is not None:
        s3local.stop(s3)
    _s3_net_rm()


def _s3_net_rm() -> None:
    run(["docker", "network", "disconnect", "-f", S3_NET, container()], check=False)
    run(["docker", "network", "rm", S3_NET], check=False)


def s3_target(s3: s3local.LocalS3, bucket: str) -> dict[str, Any]:
    """The setup API's backup form; the endpoint is the S3 address the bed reaches."""
    t = s3.target(bucket)
    t["target"]["settings"]["endpoint"] = f"https://{S3_IP}:{S3_PORT}"
    return {"kind": "s3", "settings": t["target"]["settings"], "secrets": t["secrets"]}


def manifest_overlay() -> dict[str, Path]:
    """The fake VPS overlay with fx-echo's state volume marked ``backup: true``."""
    import yaml

    files = bed.packed_sources()
    m = yaml.safe_load(files["fx-echo.yaml"].read_text())
    for v in m["volumes"]:
        v["backup"] = True
    out = STATE / "fx-echo.yaml"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(yaml.safe_dump(m, sort_keys=False))
    return {**files, "fx-echo.yaml": out}


def provision_config() -> Any:
    """The fake VPS defaults (app = SELFMCP_APP_IMAGE, runner and egress images) plus
    vaultd, a small overlay (sources only) and fx-echo with a backed-up volume."""
    from selfmcp_installer.provision import ProvisionConfig

    cfg = bed.config(
        vault=True,
        overlay={"compose.yaml": Path(__file__).with_name("overlay.compose.yaml"),
                 **manifest_overlay()},
        app_env={"SELFMCP_CONNECTORS_SOURCES_DIR": "/opt/e2e"},
        healthz_timeout=300)
    data = cfg.model_dump()
    data["images"]["vaultd"] = {"ref": VAULTD_IMAGE,
                                "archive": bed.image_archive(VAULTD_IMAGE, "vaultd")}
    # the provisioner places the backup overlay, the host job and its timers (ADR 0078)
    data["images"]["backup"] = {"ref": BACKUP_IMAGE,
                                "archive": bed.image_archive(BACKUP_IMAGE, "backup")}
    return ProvisionConfig.model_validate(data)


def fresh_server() -> tuple[Any, Any]:
    """Destroy the bed (its own volumes only), bring up a fresh one, join it to the S3
    network, provision. Returns (config, report)."""
    from selfmcp_installer.provision import provision

    bed.down()
    bed.up()
    run(["docker", "network", "connect", S3_NET, container()])
    cfg = provision_config()
    return cfg, asyncio.run(provision(cfg))


def backup_job_placed() -> None:
    """The provisioner placed the job: script, timers enabled, overlay, image ref."""
    sh("test -x /usr/local/sbin/selfmcp-backup && test -f compose.backup.yaml && "
       "grep -q '^SELFMCP_BACKUP_IMAGE=' .env && "
       "systemctl is-enabled selfmcp-backup.timer selfmcp-backup-check.timer >/dev/null")


def ca_on_bed(s3: s3local.LocalS3) -> None:
    """A private CA for the local S3: the nightly job adds compose.backup.local.yaml (the
    restore gets the CA through ``--cacert``)."""
    run(["docker", "cp", str(s3.ca), f"{container()}:/opt/selfmcp/backup-ca.pem"])
    sh("chmod 0644 backup-ca.pem && cat > compose.backup.local.yaml <<'YAML'\n"
       "services:\n  backup:\n    environment:\n      SELFMCP_BACKUP_CACERT: /ca.pem\n"
       "    volumes:\n      - ./backup-ca.pem:/ca.pem:ro\nYAML")


SETUP_PY = r"""
import json, sys, urllib.request, pyotp
a = json.load(sys.stdin)
B = "http://127.0.0.1:8000/setup/api"
def post(p, body):
    r = urllib.request.Request(B + p, data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": "Bearer " + a["token"],
                 "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(r, timeout=300))
o = post("/owner", {"password": a["password"]})
s = post("/totp", {})["secret"]
post("/totp/confirm", {"code": pyotp.TOTP(s).now()})
b = post("/backup", a["backup"])
print(json.dumps({"recovery_phrase": o["recovery_phrase"],
                  "restic_password": b["restic_password"], "totp_secret": s}))
"""

LEDGER_PY = r"""
import sys
from pathlib import Path
from selfmcp_server.modules.outbox.ledger import FileLedger
print("claimed" if FileLedger(Path("/data/outbox/sent")).claim(sys.stdin.read().strip())
      else "already")
"""


SIGNIN_PY = r"""
import json, sys, urllib.error, urllib.request, pyotp
a = json.load(sys.stdin)
r = urllib.request.Request("http://127.0.0.1:8000/setup/api/session", method="POST",
    data=json.dumps({"password": a["password"],
                     "code": pyotp.TOTP(a["totp"]).now()}).encode(),
    headers={"Content-Type": "application/json"})
try:
    print(json.dumps({"ok": "session" in json.load(urllib.request.urlopen(r, timeout=60))}))
except urllib.error.HTTPError as e:
    print(json.dumps({"ok": False, "status": e.code}))
"""

# A draft through the app's own outbox service (its catalog entry is fx-echo's tool).
DRAFT_PY = r"""
import asyncio, json, sys
from selfmcp_core.contracts import Approval
from selfmcp_core.settings import Settings
from selfmcp_core.testing.fakes import call_context, principal
from selfmcp_server.app import build_context
a = json.load(sys.stdin)
ctx = build_context(Settings())
async def main():
    ob, cat = ctx.services.outbox, ctx.services.catalog
    try:
        if a["op"] == "create":
            # the hub syncs a fresh runner's tools into the catalog shortly after
            # `install` returns ready: wait for the entry instead of racing it
            for _ in range(120):
                hits = [e for e in await cat.active() if e.upstream_id == a["instance"]]
                if hits:
                    break
                await asyncio.sleep(0.5)
            entry = hits[0]
            d = await ob.create_draft(entry, {"text": a["text"]}, call_context(principal()))
            return {"draft": d.id}
        row = await ob.store.get(a["draft"])
        if a["op"] == "send":  # what a send does: ledger marker, then the outcome
            claimed = ob.ledger.claim(row.idempotency_key)
            now = ob.clock.now()
            ok = claimed and await ob.store.transition(row.id, "pending", "sending",
                                                       sending_at=now)
            ok = ok and await ob.store.transition(row.id, "sending", "sent",
                                                  result={"text": "delivered"}, sent_at=now)
            return {"sent": bool(ok)}
        if a["op"] == "approve":
            try:
                await ob.approve(row.id, Approval(method="cli", decided_by="owner",
                                                  decided_at=ob.clock.now()))
                return {"approve": "sent"}
            except Exception as e:
                return {"approve": type(e).__name__}
        return {"status": row.status, "code": (row.result or {}).get("code")}
    finally:
        if ctx._engine is not None:
            await ctx._engine.dispose()
print(json.dumps(asyncio.run(main()), default=str))
"""


def draft(op: str, **kw: Any) -> dict[str, Any]:
    out = app(f"python -c {shlex.quote(DRAFT_PY)}", input_=json.dumps({"op": op, **kw}
                                                                    ).encode())
    return dict(json.loads(out.strip().splitlines()[-1]))


def owner_signs_in(password: str, totp: str) -> bool:
    out = app(f"python -c {shlex.quote(SIGNIN_PY)}",
              input_=json.dumps({"password": password, "totp": totp}).encode())
    return bool(json.loads(out.strip().splitlines()[-1])["ok"])


def snapshot_paths() -> list[str]:
    """``restic ls`` of the latest snapshot through the runner, plan piped from the app
    exactly as the nightly job does (it never touches a command line)."""
    out = sh("docker compose exec -T app selfmcp backup plan --json | docker run --rm -i "
             "--network selfmcp_edge -v selfmcp_data:/data "
             "-v /opt/selfmcp/backup-ca.pem:/ca.pem:ro -e SELFMCP_BACKUP_CACERT=/ca.pem "
             f"{BACKUP_IMAGE} ls")
    return list(json.loads(out.strip().splitlines()[-1])["paths"])


def owner_setup(password: str, backup: dict[str, Any]) -> dict[str, str]:
    token = app("selfmcp admin setup-token").strip().splitlines()[-1]
    body = json.dumps({"token": token, "password": password, "backup": backup}).encode()
    out = app(f"python -c {shlex.quote(SETUP_PY)}", input_=body)
    return dict(json.loads(out.strip().splitlines()[-1]))


def ledger_claim(key: str) -> str:
    return app(f"python -c {shlex.quote(LEDGER_PY)}", input_=key.encode()).strip()


def connector(args: str) -> Any:
    out = app(f"selfmcp connector {args} 2>&1")
    starts = [i for i in (out.find("{"), out.find("[")) if i >= 0]
    return json.loads(out[min(starts):])
