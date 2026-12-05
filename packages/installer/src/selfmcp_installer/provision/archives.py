"""Image archives for a cloud install from a source checkout (ADR 0103).

Until releases publish images (B8) a server cannot pull ``selfmcp-*`` images, so the
installer uploads ``docker save`` archives (``ImageSpec.archive``). ``write_settings``
saves every built image once per image id (``docker save | gzip``) and writes the
``--provision-settings`` file ``selfmcp-install start`` reads: the archives, the
connector profile (runner and egress images, orchestrator) and the bigger-host memory
limits that were checked on the test VPS (ADR 0095).
"""

from __future__ import annotations

import gzip
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import yaml

# name in ProvisionConfig.images -> image repository (tag given by the caller)
REPOS: Mapping[str, str] = {
    "app": "selfmcp-app", "vaultd": "selfmcp-vaultd",
    "runner_python": "selfmcp-runner-python", "runner_node": "selfmcp-runner-node",
    "egress_proxy": "selfmcp-egress-proxy"}
# MB per service with the connector profile on the test VPS (checked live, ADR 0095)
FULL_MEM_LIMITS: Mapping[str, int] = {"app": 768, "worker": 384, "orchestrator": 256}
SETTINGS_NAME = "provision.yaml"

Run = Callable[[list[str]], str]


def _run(argv: list[str]) -> str:
    return subprocess.run(argv, check=True, text=True, capture_output=True).stdout  # noqa: S603


def _save(ref: str, target: Path) -> None:
    tmp = target.with_suffix(".tmp")
    with subprocess.Popen(["docker", "save", ref],  # noqa: S603, S607 - local docker
                          stdout=subprocess.PIPE) as save, \
            gzip.open(tmp, "wb", compresslevel=1) as out:
        assert save.stdout is not None
        shutil.copyfileobj(save.stdout, out, 1 << 20)
    if save.returncode != 0:
        raise RuntimeError(f"docker save {ref} failed")
    tmp.replace(target)


def write_settings(out_dir: Path, tag: str, *, run: Run = _run,
                   save: Callable[[str, Path], None] = _save,
                   connectors: bool = True) -> Path:
    """Archive ``<repo>:<tag>`` for every image (reused while the image id is the same)
    and write ``out_dir/provision.yaml``. Returns the settings path."""
    images_dir = out_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    names = [n for n in REPOS if connectors or n in ("app", "vaultd")]
    images: dict[str, dict[str, str]] = {}
    for name in names:
        ref = f"{REPOS[name]}:{tag}"
        image_id = run(["docker", "image", "inspect", "-f", "{{.Id}}", ref]).strip()
        target = images_dir / f"{name}-{image_id.split(':')[-1][:16]}.tar.gz"
        if not target.exists():
            save(ref, target)
        images[name] = {"ref": ref, "archive": f"images/{target.name}"}
    data: dict[str, object] = {"images": images}
    if connectors:
        data.update(connectors=True, mem_limits=dict(FULL_MEM_LIMITS),
                    healthz_timeout=300, tls_timeout=300)
    path = out_dir / SETTINGS_NAME
    path.write_text("# Written by `make vps-install` (ADR 0103); no secrets in here.\n"
                    + yaml.safe_dump(data, sort_keys=True), encoding="utf-8")
    return path
