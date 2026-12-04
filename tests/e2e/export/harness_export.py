"""Beds for ``make e2e-export-import`` (PLAN M6, ADR 0075): two Local stacks on this
machine's Docker (one compose project per stack and run, vaultd included) and one Cloud
stack provisioned on a fresh fake VPS of its own (project ``selfmcp-e2eexport``, own
ports, own state dir), so it never touches another bed or stack.

Secrets are made at run time (owner password, recovery phrase from the real vaultd) and
reach processes only through environment variables, never as arguments. Volumes of the
Local stacks are kept (``compose down`` without ``-v``); the fake VPS bed is recreated
from scratch at the start of a run (its own volumes only), as ``make fakevps-e2e`` does.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
STATE = ROOT / "build" / "e2e-export"
BED_PROJECT = os.environ.get("E2E_EXPORT_BED", "selfmcp-e2eexport")
BED_ENV = {
    "FAKEVPS_PROJECT": BED_PROJECT, "FAKEVPS_STATE": str(STATE / "bed"),
    "FAKEVPS_SSH_PORT": os.environ.get("E2E_EXPORT_SSH_PORT", "2262"),
    "FAKEVPS_HTTP_PORT": os.environ.get("E2E_EXPORT_HTTP_PORT", "8128"),
    "FAKEVPS_HTTPS_PORT": os.environ.get("E2E_EXPORT_HTTPS_PORT", "8483"),
    "FAKEVPS_PEBBLE_MGMT_PORT": os.environ.get("E2E_EXPORT_PEBBLE_PORT", "15030"),
}
os.environ.update(BED_ENV)  # before the fake VPS harness reads them
sys.path.insert(0, str(ROOT / "tests" / "fake_vps"))
import harness as bed  # noqa: E402

APP_IMAGE = os.environ.get("SELFMCP_APP_IMAGE", "selfmcp-app:e2eexport")
VAULTD_IMAGE = os.environ.get("SELFMCP_VAULTD_IMAGE", "selfmcp-vaultd:e2eexport")
XFER = STATE / "xfer"  # bind-mounted into one-shot containers as /xfer
OPS_OVERLAY = ROOT / "deploy" / "compose.ops.yaml"
SECRET_ENV = ("SELFMCP_RECOVERY_PHRASE", "SELFMCP_VAULT_PASSWORD",
              "SELFMCP_EXPORT_DATABASE_URL")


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


def xfer_dir() -> Path:
    XFER.mkdir(parents=True, exist_ok=True)
    os.chmod(XFER, 0o777)  # the app container writes as its own uid
    return XFER


# ------------------------------------------------------------------ Local stacks


@dataclass
class Local:
    name: str
    stack: Any  # selfmcp_installer.localmode.stack.LocalStack

    @property
    def url(self) -> str:
        return str(self.stack.url)

    def compose(self, *args: str, **kw: Any) -> str:
        return run(self.stack.compose(*args), **kw)

    def owner_db_url(self) -> str:
        from selfmcp_installer.provision.render import parse_env

        pw = parse_env(self.stack.env_file.read_text("utf-8"))["POSTGRES_PASSWORD"]
        return f"postgresql://selfmcp:{pw}@postgres:5432/selfmcp"

    def psql(self, sql: str) -> str:
        return self.compose("exec", "-T", "postgres", "psql", "-U", "selfmcp", "-d",
                            "selfmcp", "-tAc", sql).strip()

    def app(self, *argv: str) -> str:
        return self.compose("exec", "-T", "app", *argv)

    def cli_once(self, *argv: str, env: dict[str, str]) -> str:
        """``selfmcp ...`` in a one-shot app container with /xfer mounted (stack stopped
        but Postgres)."""
        flags = [x for n in env for x in ("-e", n)]
        cmd = self.stack.compose("run", "--rm", "--no-deps", "-T", "-v", f"{xfer_dir()}:/xfer",
                                 *flags, "--entrypoint", "selfmcp", "app", *argv)
        at = cmd.index("--env-file")
        cmd[at:at] = ["-f", str(OPS_OVERLAY)]  # memory for Argon2id (ADR 0075)
        return run(cmd, env=env)

    def stop_for_move(self) -> None:
        self.compose("stop", "app", "worker", "vaultd")

    def start(self, unlock: dict[str, str]) -> str:
        """Up after an import: vaultd is not ready until the owner unlocks the vault and
        its server key is installed (`selfmcp backup restore-keys`, ADR 0078)."""
        self.compose("up", "-d", "vaultd", "app", timeout=900)
        wait_healthz(self.url + "/healthz")
        out = run(self.stack.compose("exec", "-T", "app", "selfmcp", "backup",
                                     "restore-keys"), input_=json.dumps(unlock).encode())
        self.compose("up", "-d", "--wait", "vaultd", "app", timeout=900)
        self.compose("up", "-d", "worker")
        return out

    def down(self) -> None:  # this stack's containers and network; volumes stay
        self.compose("down", check=False, timeout=300)


def wait_healthz(url: str, budget: float = 300) -> None:
    import httpx

    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        try:
            if httpx.get(url, timeout=3).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    raise TimeoutError(url)


def local_stack(name: str, home: Path, port: int) -> Local:
    from selfmcp_installer.daemon import Host, current_kind
    from selfmcp_installer.localmode.stack import LocalStack, repo_bundle, vault_overlay_dir

    bundle = repo_bundle()
    assert bundle is not None
    host = Host(kind=current_kind(), env={"HOME": str(home)})
    project = f"selfmcp-e2eexport-{name}-{secrets.token_hex(3)}"
    st = LocalStack(host=host, state_dir=home / ".selfmcp" / "local", bundle_dir=bundle,
                    port=port, app_image=APP_IMAGE, project=project,
                    vaultd_image=VAULTD_IMAGE, vault_dir=vault_overlay_dir(bundle))
    st.write_env()
    loc = Local(name, st)
    print(f"local stack {name}: project {project} on {st.url} (volumes kept)")
    loc.compose("up", "-d", "--remove-orphans", timeout=1800)
    wait_healthz(loc.url + "/healthz")
    st.ensure_vault_role()
    wait_healthz(loc.url + "/healthz")
    return loc


# ------------------------------------------------------------------ fake VPS (Cloud)


def bed_container() -> str:
    return f"{BED_PROJECT}-fakevps-1"


def bed_sh(cmd: str, *, env: dict[str, str] | None = None, timeout: float = 900) -> str:
    """A shell command as root on the bed, in the deployed stack's folder."""
    flags = [x for n in (env or {}) for x in ("-e", n)]
    return run(["docker", "exec", *flags, bed_container(), "sh", "-c",
                f"cd /opt/selfmcp && {cmd}"], env=env, timeout=timeout)


def bed_compose(args: str, **kw: Any) -> str:
    return bed_sh(f"docker compose {args}", **kw)


def bed_wait_app(budget_s: int = 300) -> None:
    probe = ("docker compose exec -T app python -c 'import urllib.request as u; "
             "u.urlopen(\"http://127.0.0.1:8000/healthz\", timeout=2)' >/dev/null 2>&1")
    bed_sh(f"for i in $(seq 1 {budget_s // 2}); do {probe} && exit 0; sleep 2; done; exit 1",
           timeout=budget_s + 60)


def bed_restore_keys(unlock: dict[str, str]) -> str:
    """vault unlock + server key on the bed (stdin only, ADR 0078)."""
    return run(["docker", "exec", "-i", bed_container(), "sh", "-c",
                "cd /opt/selfmcp && docker compose exec -T app selfmcp backup restore-keys"],
               input_=json.dumps(unlock).encode(), timeout=300)


def bed_owner_db_url_sh() -> str:
    """Shell snippet: the owner URL from the bed's own .env, never printed."""
    return ("SELFMCP_EXPORT_DATABASE_URL=postgresql://selfmcp:$(grep '^POSTGRES_PASSWORD=' "
            ".env | cut -d= -f2-)@postgres:5432/selfmcp")


def bed_psql(sql: str) -> str:
    return bed_compose(f"exec -T postgres psql -U selfmcp -d selfmcp -tAc {json.dumps(sql)}"
                       ).strip()


def cloud_up() -> Any:
    """Fresh bed, then the installer's provisioning (Cloud profile + vaultd, no
    connectors) over SSH, as a real install does."""
    import asyncio

    from selfmcp_installer.provision import ProvisionConfig, provision

    bed.down()
    bed.up()
    cfg = ProvisionConfig.model_validate({
        "host": "127.0.0.1", "port": int(BED_ENV["FAKEVPS_SSH_PORT"]), "user": "root",
        "password": bed.root_password(), "key_path": Path(bed.STATE) / "ssh" / "id_ed25519",
        "known_hosts_path": Path(bed.STATE) / "ssh" / "known_hosts", "env": "fakevps",
        "hostname_chain": False, "vault": True, "site_address": bed.SITE,
        "acme_ca": "https://pebble:14000/dir", "acme_root": bed.pebble_minica(),
        "extra_hosts": {"pebble": bed.pebble_ip()}, "bundle_dir": ROOT / "deploy",
        "images": {"app": {"ref": APP_IMAGE, "archive": bed.image_archive(APP_IMAGE, "app")},
                   "vaultd": {"ref": VAULTD_IMAGE,
                              "archive": bed.image_archive(VAULTD_IMAGE, "vaultd")}},
        "connectors": False, "healthz_timeout": 300,
    })
    return asyncio.run(provision(cfg))


def bed_put(local: Path, name: str) -> None:
    bed_sh("mkdir -p /root/xfer && chmod 777 /root/xfer")
    run(["docker", "cp", str(OPS_OVERLAY), f"{bed_container()}:/root/xfer/compose.ops.yaml"])
    run(["docker", "cp", str(local), f"{bed_container()}:/root/xfer/{name}"])
    bed_sh(f"chmod 644 /root/xfer/{name}")


def bed_get(name: str, local: Path) -> None:
    run(["docker", "cp", f"{bed_container()}:/root/xfer/{name}", str(local)])


def bed_cli_once(args: str, *, env: dict[str, str]) -> str:
    flags = " ".join(f"-e {n}" for n in (*env, "SELFMCP_EXPORT_DATABASE_URL"))
    files = "$(grep '^COMPOSE_FILE=' .env | cut -d= -f2-):/root/xfer/compose.ops.yaml"
    return bed_sh(f"export {bed_owner_db_url_sh()}; export COMPOSE_FILE={files}; "
                  f"docker compose run --rm --no-deps -T "
                  f"-v /root/xfer:/xfer {flags} --entrypoint selfmcp app {args}", env=env)
