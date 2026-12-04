"""The Local mode stack: the shipped compose file with the ``local`` profile on
``http://127.0.0.1:<port>`` (ARCH §1.3). State lives in ``~/.selfmcp/local/``
(``local.env`` owner-only, generated once and kept); data lives in Docker volumes, which
the installer never removes.

vaultd runs in Local mode too (ADR 0073 #2): the same overlays as Cloud
(``compose.vaultd.yaml`` + ``compose.peers.yaml``), its own image, and its own database
role once the app's migration made the ``vault_*`` tables (``ensure_vault_role``). Nothing
in them is Linux-host specific: the socket lives in a named volume inside Docker's own
Linux VM (Docker Desktop on macOS, WSL 2 on Windows), so ``SO_PEERCRED`` works there.
"""

from __future__ import annotations

import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import SecretStr

from selfmcp_installer.contracts.phase import PhaseFailed

if TYPE_CHECKING:
    from selfmcp_installer.daemon import Completed, Host

PROJECT = "selfmcp"  # distinct from the dev projects (selfmcp-local, selfmcp-demo)
DEFAULT_PORT = 8765
# The pinned app image of this installer release (by digest). No release is published
# yet, so a build without one asks for ``--app-image`` instead of pulling a dev tag
# (``selfmcp-app:dev`` exists only on a developer's machine).
RELEASE_APP_IMAGE: str | None = None
NO_IMAGE_HINT = ("this installer build names no SelfMCP app image (no release is published "
                 "yet). Run: selfmcp-install resume --app-image <image reference>, or use "
                 "a release build of the installer")

# Same for the vault daemon image (ARCH §6.4); a build without one asks for
# ``--vaultd-image``.
RELEASE_VAULTD_IMAGE: str | None = None
NO_VAULTD_IMAGE_HINT = ("this installer build names no SelfMCP vault image (no release is "
                        "published yet). Run: selfmcp-install resume --vaultd-image <image "
                        "reference>, or use a release build of the installer")
VAULTD_OVERLAYS = ("compose.vaultd.yaml", "compose.peers.yaml")
VAULT_TABLE_PROBE = "SELECT tableowner FROM pg_tables WHERE tablename = 'vault_meta'"
# Reads the database owner's URL from stdin, so it is never an argument of any process.
DB_ROLE_SCRIPT = ('IFS= read -r u; SELFMCP_VAULTD_ADMIN_DATABASE_URL="$u" '
                  'exec selfmcp-vaultd db-role')

HttpGet = Callable[[str], Awaitable[int]]


async def http_status(url: str) -> int:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=3.0) as c:
            return (await c.get(url)).status_code
    except httpx.HTTPError:
        return 0


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def pick_port(preferred: int = DEFAULT_PORT, *, free: Callable[[int], bool] = port_free,
              tries: int = 20) -> int:
    for p in range(preferred, preferred + tries):
        if free(p):
            return p
    raise PhaseFailed(f"no free local port between {preferred} and {preferred + tries - 1}")


def packaged_bundle() -> Path | None:
    """``selfmcp_installer/_deploy`` inside an installed wheel (pyproject force-include)."""
    from importlib.resources import files

    cand = files("selfmcp_installer") / "_deploy" / "compose.yaml"
    try:
        path = Path(str(cand))
    except TypeError:  # pragma: no cover - zip import; wheels are installed unpacked
        return None
    return path.parent if path.is_file() else None


def repo_bundle() -> Path | None:
    """The shipped bundle, else ``deploy/`` of a source checkout (editable install)."""
    got = packaged_bundle()
    if got is not None:
        return got
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "deploy" / "compose.yaml"
        if cand.is_file():
            return cand.parent
    return None


def vault_overlay_dir(bundle: Path) -> Path | None:
    """Where the vaultd overlays are: inside the bundle in an installed wheel, else
    ``packages/vaultd`` of a source checkout next to ``deploy/``."""
    for cand in (bundle, bundle.parent / "packages" / "vaultd"):
        if all((cand / n).is_file() for n in VAULTD_OVERLAYS):
            return cand
    return None


def vaultd_image(configured: str | None) -> str:
    """``--vaultd-image``, else the release pin; neither → ``NeedsUser``."""
    from selfmcp_installer.contracts.phase import NeedsUser

    got = configured or RELEASE_VAULTD_IMAGE
    if not got:
        raise NeedsUser(NO_VAULTD_IMAGE_HINT)
    return got


def app_image(configured: str | None) -> str:
    """``--app-image``, else the release pin; neither → ``NeedsUser`` (never a dev tag)."""
    from selfmcp_installer.contracts.phase import NeedsUser

    got = configured or RELEASE_APP_IMAGE
    if not got:
        raise NeedsUser(NO_IMAGE_HINT)
    return got


@dataclass(frozen=True)
class LocalStack:
    host: Host
    state_dir: Path  # ~/.selfmcp/local
    bundle_dir: Path
    port: int
    app_image: str
    docker: str = "docker"
    project: str = PROJECT
    vaultd_image: str | None = None  # None: no vaultd (only a stack from before ADR 0073)
    vault_dir: Path | None = None  # compose.vaultd.yaml + compose.peers.yaml

    @property
    def env_file(self) -> Path:
        return self.state_dir / "local.env"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def vault(self) -> bool:
        return self.vaultd_image is not None and self.vault_dir is not None

    def compose(self, *args: str) -> list[str]:
        files = ["-f", str(self.bundle_dir / "compose.yaml")]
        if self.vault:
            assert self.vault_dir is not None
            for name in VAULTD_OVERLAYS:
                files += ["-f", str(self.vault_dir / name)]
        return [self.docker, "compose", "-p", self.project, *files, "--env-file",
                str(self.env_file), *args]

    def write_env(self, *, vault_role: bool | None = None) -> Path:
        from selfmcp_installer.provision.local import write_local_env

        self.host.owner_only_dir(self.state_dir)
        return write_local_env(self.state_dir, port=self.port, app_image=self.app_image,
                               vaultd_image=self.vaultd_image if self.vault else None,
                               vault_role=vault_role)

    def ensure_vault_role(self) -> bool:
        """vaultd's own Postgres role owns the ``vault_*`` tables (ADR 0049, 0064, 0073),
        as the Cloud step ``vault_db_role`` does: after the app's migration made them,
        ``selfmcp-vaultd db-role`` as the database owner, then vaultd is switched to its
        own role in ``local.env`` and recreated, and this waits until it is healthy.
        Returns True when it changed something; safe to run again."""
        from selfmcp_installer.provision.render import VAULT_ROLE, parse_env

        if not self.vault:
            return False
        probe = self.host.runner(self.compose(
            "exec", "-T", "postgres", "psql", "-U", "selfmcp", "-d", "selfmcp", "-tAc",
            VAULT_TABLE_PROBE), timeout=120)
        owner = probe.text().strip()
        env = parse_env(self.env_file.read_text("utf-8")) if self.env_file.is_file() else {}
        if owner == VAULT_ROLE and "SELFMCP_VAULTD_DATABASE_URL" in env:
            return False
        if probe.returncode != 0 or not owner:
            raise PhaseFailed("the vault tables do not exist yet; the app's database "
                              "migration did not finish")
        self.write_env(vault_role=True)
        pw = parse_env(self.env_file.read_text("utf-8"))["POSTGRES_PASSWORD"]
        admin = f"postgresql://selfmcp:{pw}@postgres:5432/selfmcp\n".encode()
        got = self.host.runner(self.compose(
            "run", "--rm", "--no-deps", "-T", "--entrypoint", "/bin/sh", "vaultd", "-c",
            DB_ROLE_SCRIPT), input=admin, timeout=300)
        if got.returncode != 0:
            raise PhaseFailed("the vault service could not take over its database tables")
        up = self.host.runner(self.compose("up", "-d", "--wait", "vaultd"), timeout=600)
        if up.returncode != 0:
            raise PhaseFailed("the vault service did not start with its own database role")
        return True

    def up(self) -> Completed:
        return self.host.runner(self.compose("up", "-d", "--remove-orphans"), timeout=1800)

    def setup_token(self) -> SecretStr:
        """The one-time owner-setup token from the app container (never printed)."""
        got = self.host.runner(self.compose("exec", "-T", "app", "selfmcp", "admin",
                                            "setup-token"), timeout=120)
        token = got.text().strip()
        if got.returncode != 0 or not token or "\n" in token:
            raise PhaseFailed("the local server did not issue an owner setup token")
        return SecretStr(token)
