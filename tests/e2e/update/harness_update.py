"""Bed for ``make e2e-update`` (PLAN M6, ADR 0076): a fresh fake VPS of its own (project
``selfmcp-e2eupdate``, own ports, own state dir under build/), provisioned by the real
installer with connectors, plus the updater overlay, a registry on the bed's loopback
(images by digest, as from GHCR) and a file release feed signed with a key made at run
time. Never touches another bed or stack; the bed is recreated at the start of a run.

Release images: r1 = the app image under test, r2 = the same with one more label (a good
update with a new digest), r3 = r2 whose ``selfmcp serve`` exits (a bad update), r5 = r2
with a migration that creates a table, waits, then fails (Postgres rolls it back), r6 = r3
with a migration that succeeds (the rollback runs the old code on a newer schema).
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "build" / "e2e-update"
BED_PROJECT = os.environ.get("E2E_UPDATE_BED", "selfmcp-e2eupdate")
BED_ENV = {
    "FAKEVPS_PROJECT": BED_PROJECT, "FAKEVPS_STATE": str(STATE / "bed"),
    "FAKEVPS_SSH_PORT": os.environ.get("E2E_UPDATE_SSH_PORT", "2272"),
    "FAKEVPS_HTTP_PORT": os.environ.get("E2E_UPDATE_HTTP_PORT", "8138"),
    "FAKEVPS_HTTPS_PORT": os.environ.get("E2E_UPDATE_HTTPS_PORT", "8493"),
    "FAKEVPS_PEBBLE_MGMT_PORT": os.environ.get("E2E_UPDATE_PEBBLE_PORT", "15040"),
}
APP_IMAGE = os.environ.get("SELFMCP_APP_IMAGE", "selfmcp-app:m6upd")
UPDATER_IMAGE = os.environ.get("SELFMCP_UPDATER_IMAGE", "selfmcp-updater:m6upd")
os.environ.update(BED_ENV)  # before the fake VPS harness reads them
os.environ["SELFMCP_APP_IMAGE"] = APP_IMAGE
sys.path.insert(0, str(ROOT / "tests" / "fake_vps"))
import harness as bed  # noqa: E402, F401 - the bed itself, used by the tests

REGISTRY_IMAGE = "registry:2.8.3"
REGISTRY = "127.0.0.1:5000"
STACK = "/opt/selfmcp"
FEED = "/opt/selfmcp-feed"
VARIANTS = {"r2": "LABEL org.selfmcp.e2e=r2\n",
            "r3": "LABEL org.selfmcp.e2e=r3\nUSER root\n"
                  "RUN printf '%s\\n' 'import sys' 'a = sys.orig_argv' "
                  "'if any(x.endswith(\"/selfmcp\") and a[i + 1:i + 2] == [\"serve\"] "
                  "for i, x in enumerate(a)):' "
                  "'    raise SystemExit(\"e2e: this release is broken\")' "
                  "> /opt/venv/lib/python3.12/site-packages/sitecustomize.py\n"
                  "USER selfmcp\n"}
HEAD = "0010_m6_ops_history"  # the head of the image under test
VERSIONS = "/opt/venv/lib/python3.12/site-packages/selfmcp_core/db/migrations/versions"
MIGRATION = """# e2e migration, never in the repo: {what}
import time

import sqlalchemy as sa
from alembic import op

revision = "{rev}"
down_revision = "{head}"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("{table}", sa.Column("id", sa.Integer, primary_key=True))
    time.sleep({sleep})
    {tail}


def downgrade() -> None:
    raise NotImplementedError("expand-only: no downgrade")
"""
MIGRATION_WAIT_S = 25  # r5: long enough to rotate a refresh token while it runs


def _migration_layer(rev: str, table: str, *, fail: bool) -> str:
    src = MIGRATION.format(
        what="fails after creating a table" if fail else "adds a table", rev=rev, head=HEAD,
        table=table, sleep=MIGRATION_WAIT_S if fail else 0,
        tail='raise RuntimeError("e2e: this migration is broken")' if fail else "pass")
    b64 = base64.b64encode(src.encode()).decode()
    return (f"USER root\nRUN echo {b64} | base64 -d > {VERSIONS}/{rev}.py\n"
            "USER selfmcp\n")


VARIANTS["r5"] = "LABEL org.selfmcp.e2e=r5\n" + _migration_layer(
    "0011_e2e_broken", "e2e_probe_broken", fail=True)
VARIANTS["r6"] = VARIANTS["r3"].replace("=r3", "=r6") + _migration_layer(
    "0011_e2e_added", "e2e_probe_added", fail=False)
FEED_OVERLAY = f"""services:
  updater:
    volumes:
      - {FEED}:/feed:ro
"""


def run(argv: list[str], *, env: dict[str, str] | None = None, timeout: float = 900,
        check: bool = True, input_: bytes | None = None) -> str:
    res = subprocess.run(argv, env={**os.environ, **(env or {})}, capture_output=True,
                         timeout=timeout, check=False, input=input_)
    out = res.stdout.decode("utf-8", "replace")
    if check and res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace")
        raise RuntimeError(f"{' '.join(argv[:6])}... exited {res.returncode}: "
                           f"{(out + err)[-3000:]}")
    return out


def bed_container() -> str:
    return f"{BED_PROJECT}-fakevps-1"


def bed_sh(cmd: str, *, env: dict[str, str] | None = None, timeout: float = 900,
           check: bool = True, input_: bytes | None = None) -> str:
    """A shell command as root on the bed, in the stack folder."""
    flags = [x for n in (env or {}) for x in ("-e", n)]
    if input_ is not None:
        flags.append("-i")
    return run(["docker", "exec", *flags, bed_container(), "sh", "-c",
                f"cd {STACK} && {cmd}"], env=env, timeout=timeout, check=check,
               input_=input_)


def compose(args: str, **kw: Any) -> str:
    return bed_sh(f"docker compose {args}", **kw)


def psql(sql: str) -> str:
    return compose(f"exec -T postgres psql -U selfmcp -d selfmcp -tAc {json.dumps(sql)}"
                   ).strip()


def put(local: Path, remote: str, mode: str = "0644") -> None:
    bed_sh(f"mkdir -p {os.path.dirname(remote)}")
    run(["docker", "cp", str(local), f"{bed_container()}:{remote}"])
    bed_sh(f"chown root:root {remote} && chmod {mode} {remote}")


def json_out(text: str) -> Any:
    """The last JSON object the CLI printed (one line or indented)."""
    lines = text.strip().splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("{"):
            try:
                return json.loads("\n".join(lines[i:]))
            except ValueError:
                continue
    raise AssertionError(f"no JSON in: {text[-1500:]}")


# ------------------------------------------------------------------ images


def build_variants() -> dict[str, str]:
    refs = {"r1": APP_IMAGE}
    for name, extra in VARIANTS.items():
        ref = f"{APP_IMAGE}-{name}"
        run(["docker", "build", "-q", "-t", ref, "-"],
            input_=f"FROM {APP_IMAGE}\n{extra}".encode())
        refs[name] = ref
    return refs


def load_into_bed(refs: list[str]) -> None:
    tar = STATE / "images.tar"
    tar.parent.mkdir(parents=True, exist_ok=True)
    run(["docker", "save", "-o", str(tar), *refs], timeout=1800)
    run(["docker", "cp", str(tar), f"{bed_container()}:/root/images.tar"], timeout=1800)
    bed_sh("docker load -q -i /root/images.tar && rm /root/images.tar", timeout=1800)
    tar.unlink()


def push_to_bed_registry(refs: dict[str, str]) -> dict[str, str]:
    """Push each image to the registry on the bed's loopback; ``name -> repo@sha256``."""
    bed_sh(f"docker rm -f e2e-registry >/dev/null 2>&1; docker run -d --name e2e-registry "
           f"--network host -e REGISTRY_HTTP_ADDR={REGISTRY} {REGISTRY_IMAGE} >/dev/null")
    for _ in range(60):
        if bed_sh(f"wget -q -O- http://{REGISTRY}/v2/ >/dev/null 2>&1 && echo up || "
                  f"curl -fs http://{REGISTRY}/v2/ >/dev/null && echo up || true").strip():
            break
        time.sleep(1)
    out: dict[str, str] = {}
    for name, ref in refs.items():
        repo = f"{REGISTRY}/selfmcp-{'updater' if name == 'updater' else 'app'}"
        tag = f"{repo}:{name}"
        bed_sh(f"docker tag {ref} {tag} && docker push -q {tag} >/dev/null", timeout=1800)
        digests = json.loads(bed_sh(f"docker image inspect -f '{{{{json .RepoDigests}}}}' "
                                    f"{tag}"))
        out[name] = next(d for d in digests if d.startswith(repo + "@"))
    return out


# ------------------------------------------------------------------ releases


class Releases:
    """Signed release metadata made on this machine with a key made at run time."""

    def __init__(self) -> None:
        self.dir = STATE / "releases"
        self.dir.mkdir(parents=True, exist_ok=True)
        for p in self.dir.iterdir():
            p.unlink()
        self.tool = ROOT / "tools" / "release.py"
        keys = json.loads(self._tool("keygen", "--out-dir", str(self.dir)))
        self.seed, self.pub = Path(keys["seed"]), Path(keys["public"])

    def _tool(self, *args: str) -> str:
        return run(["uv", "run", "python", str(self.tool), *args], timeout=300)

    def make(self, name: str, *, version: str, seq: int, images: dict[str, str],
             published_at: datetime | None = None, valid_days: int = 14,
             migration_head: str | None = None) -> tuple[Path, Path]:
        img = self.dir / f"{name}.images.json"
        img.write_text(json.dumps(images))
        rel, sig = self.dir / f"{name}.release.json", self.dir / f"{name}.release.json.minisig"
        when = published_at or datetime.now(UTC) - timedelta(days=4)
        self._tool("build", "--version", version, "--seq", str(seq), "--images", str(img),
                   "--min-from", "0", "--previous-head", "0009_m5_tool_call_write_key",
                   "--published-at", when.isoformat(), "--valid-days", str(valid_days),
                   "--out", str(rel),
                   *(["--migration-head", migration_head] if migration_head else []))
        self._tool("sign", "--release", str(rel), "--seed-file", str(self.seed),
                   "--out", str(sig))
        return rel, sig


def publish(rel: Path, sig: Path, *, tamper: bool = False) -> None:
    """Make ``rel`` the current release on the stable channel of the bed's file feed."""
    if tamper:
        doc = json.loads(rel.read_bytes())
        doc["changelog"] = "tampered after signing"
        t = rel.with_name("tampered.release.json")
        t.write_text(json.dumps(doc, sort_keys=True, separators=(",", ":")))
        rel = t
    put(rel, f"{FEED}/stable/release.json")
    put(sig, f"{FEED}/stable/release.json.minisig")


# ------------------------------------------------------------------ updater


def add_updater(key_pub: Path) -> None:
    """The shipped overlay + the e2e feed mount, pinned in .env, started; the app is
    recreated to get the updater link (SELFMCP_UPDATER_URL/TOKEN)."""
    put(ROOT / "deploy" / "compose.updater.yaml", f"{STACK}/compose.updater.yaml")
    feed = STATE / "compose.e2e-feed.yaml"
    feed.write_text(FEED_OVERLAY)
    put(feed, f"{STACK}/compose.e2e-feed.yaml")
    put(key_pub, f"{FEED}/key.pub")
    owner = bed_sh("stat -c '%u:%g %a' .env").split()
    lines = bed_sh("cat .env").splitlines()
    token = secrets.token_urlsafe(32)  # made here, written to the bed's 0600 .env only
    out = []
    for ln in lines:
        if ln.startswith("COMPOSE_FILE="):
            ln += ":compose.updater.yaml:compose.e2e-feed.yaml"
        out.append(ln)
    out += [f"SELFMCP_UPDATER_IMAGE={UPDATER_IMAGE}", "SELFMCP_UPDATER_FEED=file:///feed",
            f"SELFMCP_UPDATER_TOKEN={token}"]
    tmp = STATE / "env.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, ("\n".join(out) + "\n").encode())
    finally:
        os.close(fd)
    try:
        run(["docker", "cp", str(tmp), f"{bed_container()}:{STACK}/.env"])
    finally:
        tmp.unlink()
    bed_sh(f"chown {owner[0]} .env && chmod {owner[1]} .env")
    compose("up -d --wait updater app", timeout=900)


def updater_phase() -> str:
    """The phase of the run in progress, from the updater's state file ("" when idle)."""
    out = compose("exec -T updater cat /var/lib/selfmcp-updater/updater/state.json",
                  check=False)
    try:
        run_ = json.loads(out).get("run") or {}
    except ValueError:
        return ""
    return str(run_.get("phase") or "")


def oauth_grant() -> dict[str, str]:
    """A real OAuth grant (DCR client + refresh token) made by the running app."""
    out = compose("exec -T app selfmcp ops health-prepare", input_=b"{}")
    return dict(json_out(out)["oauth"])


REFRESH = ("import json,sys,httpx;g=json.load(sys.stdin);r=httpx.post("
           "'http://127.0.0.1:8000/oauth/token',data={'grant_type':'refresh_token',"
           "'refresh_token':g['refresh_token'],'client_id':g['client_id'],"
           "'client_secret':g['client_secret']},timeout=20);"
           "print(json.dumps({'status':r.status_code,'rt':(r.json().get('refresh_token')"
           " if r.status_code==200 else '')}))")


def oauth_refresh(grant: dict[str, str]) -> tuple[int, str]:
    """One refresh at /oauth/token from inside the app container: (status, new token).
    The grant travels on stdin, never on a command line."""
    out = compose(f"exec -T app python -c {json.dumps(REFRESH)}",
                  input_=json.dumps(grant).encode(), check=False)
    try:
        d = json_out(out)
    except AssertionError:
        return 0, ""
    return int(d["status"]), str(d.get("rt") or "")


def updater(args: str, *, check: bool = False) -> dict[str, Any]:
    out = compose(f"exec -T updater selfmcp-updater {args} 2>/dev/null", check=check,
                  timeout=1800)
    return dict(json_out(out))


def connector_cli(args: str) -> Any:
    out = compose(f"exec -T app selfmcp connector {args} 2>&1")
    starts = [i for i in (out.find("{"), out.find("[")) if i >= 0]
    return json.loads(out[min(starts):])


def instances() -> dict[str, dict[str, Any]]:
    return {i["instance"]: i for i in connector_cli("list")}


def running_containers() -> set[str]:
    return set(bed_sh("docker ps --format '{{.Names}}'").split())


def service_image(service: str) -> str:
    cid = compose(f"ps -q {service}").strip()
    return bed_sh(f"docker inspect -f '{{{{.Config.Image}}}}' {cid}").strip()
