"""The Local mode stack: the shipped compose file with the ``local`` profile on
``http://127.0.0.1:<port>`` (ARCH §1.3). State lives in ``~/.selfmcp/local/``
(``local.env`` owner-only, generated once and kept); data lives in Docker volumes, which
the installer never removes.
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

    @property
    def env_file(self) -> Path:
        return self.state_dir / "local.env"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def compose(self, *args: str) -> list[str]:
        return [self.docker, "compose", "-p", self.project, "-f",
                str(self.bundle_dir / "compose.yaml"), "--env-file", str(self.env_file),
                *args]

    def write_env(self) -> Path:
        from selfmcp_installer.provision.local import write_local_env

        self.host.owner_only_dir(self.state_dir)
        return write_local_env(self.state_dir, port=self.port, app_image=self.app_image)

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
