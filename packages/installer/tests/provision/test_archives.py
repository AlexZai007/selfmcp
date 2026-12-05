"""``python -m selfmcp_installer.provision archives`` (ADR 0103): every image saved once
per image id, and a settings file ``start --provision-settings`` accepts."""

from __future__ import annotations

from pathlib import Path

from selfmcp_installer import cli
from selfmcp_installer.provision.archives import REPOS, write_settings
from selfmcp_installer.provision.config import ImageSpec, load_settings


def test_archives_and_settings(tmp_path: Path) -> None:
    saved: list[str] = []

    def run(argv: list[str]) -> str:
        return "sha256:" + argv[-1].split(":")[0].replace("selfmcp-", "").ljust(20, "0")

    def save(ref: str, target: Path) -> None:
        saved.append(ref)
        target.write_bytes(b"archive")

    path = write_settings(tmp_path, "realvps-amd64", run=run, save=save)
    assert sorted(saved) == sorted(f"{r}:realvps-amd64" for r in REPOS.values())
    write_settings(tmp_path, "realvps-amd64", run=run, save=save)
    assert len(saved) == len(REPOS)  # same image ids: nothing saved again
    raw = load_settings(path)
    assert raw["connectors"] is True and raw["mem_limits"]["app"] == 768
    for spec in raw["images"].values():
        ImageSpec.model_validate(spec)  # the archive paths resolve next to the file
    assert set(raw) <= cli.SETTINGS_KEYS
