"""Package data of the installer wheel (ADR 0070): the deploy bundle with the vaultd
overlays, the curated catalog and every first-party connector manifest are listed in
pyproject ``force-include``, and the layout they land in is what the installer reads.
The wheel itself is built and installed by ``make dist-check`` (tools/dist_check.py)."""

from __future__ import annotations

import re
import shutil
import tomllib
from pathlib import Path
from typing import Any

from provision_fakes import BUNDLE

from selfmcp_installer.migrate.catalog import load_catalog
from selfmcp_installer.provision import ProvisionConfig
from selfmcp_installer.provision import steps as st
from selfmcp_installer.upload.runtime import packaged_catalog

PKG = Path(__file__).resolve().parents[2]
REPO = PKG.parents[1]
INCLUDE: dict[str, str] = tomllib.loads((PKG / "pyproject.toml").read_text())[
    "tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]


def _dest(src: str) -> str:
    return INCLUDE[src].removeprefix("selfmcp_installer/")


def test_every_first_party_manifest_is_shipped() -> None:
    ids = sorted(p.name for p in (REPO / "connectors").iterdir()
                 if not p.name.startswith(("_", ".")) and
                 (p / "selfmcp.connector.yaml").is_file())
    assert ids, "no first-party connectors found"
    for cid in ids:
        src = f"../../connectors/{cid}/selfmcp.connector.yaml"
        assert _dest(src) == f"_catalog/first_party/{cid}/selfmcp.connector.yaml", cid
    assert _dest("../../catalog/connectors") == "_catalog/curated"
    assert _dest("../../catalog/local-only") == "_catalog/local_only"


def test_every_bundle_file_the_provisioner_reads_is_shipped() -> None:
    source = Path(st.__file__).read_text()
    read = set(re.findall(r'ctx\.bundle\("([^"]+)"\)', source))
    assert {"compose.yaml", "app-start.sh", "db-migrate.sh"} <= read
    shipped = {d.removeprefix("selfmcp_installer/_deploy/") for d in INCLUDE.values()
               if d.startswith("selfmcp_installer/_deploy/")}
    missing = {f for f in read if f not in shipped and f.split("/", 1)[0] not in shipped}
    assert not missing, missing
    assert {"compose.vaultd.yaml", "compose.peers.yaml"} <= shipped


def _wheel_layout(tmp: Path) -> Path:
    """Copy the force-included sources where the wheel puts them."""
    for src, dest in INCLUDE.items():
        s, d = (PKG / src).resolve(), tmp / dest
        d.parent.mkdir(parents=True, exist_ok=True)
        if s.is_dir():
            shutil.copytree(s, d)
        else:
            shutil.copyfile(s, d)
    return tmp / "selfmcp_installer"


def test_installed_layout_gives_the_same_catalog(tmp_path: Path) -> None:
    pkg = _wheel_layout(tmp_path)
    found = packaged_catalog(pkg)
    assert found is not None
    shipped = load_catalog(*found, local_only_dir=found[0].parent / "local_only")
    source = load_catalog(REPO / "catalog" / "connectors", REPO / "connectors",
                          local_only_dir=REPO / "catalog" / "local-only")
    assert [m.id for m in shipped.local_only] == [m.id for m in source.local_only]
    assert shipped.local_only and shipped.signals == source.signals
    assert [m.id for m in shipped.curated] == [m.id for m in source.curated]
    assert [m.id for m in shipped.installed] == [m.id for m in source.installed]
    assert {"mail", "telegram"} <= {m.id for m in shipped.installed}
    assert packaged_catalog(tmp_path / "nowhere") is None


def test_installed_bundle_has_the_vaultd_overlays(tmp_path: Path,
                                                  cfg_data: dict[str, Any]) -> None:
    bundle = _wheel_layout(tmp_path) / "_deploy"
    cfg = ProvisionConfig.model_validate({**cfg_data, "bundle_dir": bundle, "vault": True})
    assert cfg.vault_overlay_dir == bundle
    src = ProvisionConfig.model_validate({**cfg_data, "bundle_dir": BUNDLE, "vault": True})
    assert src.vault_overlay_dir == REPO / "packages" / "vaultd"


def test_installed_bundle_has_the_release_key(tmp_path: Path) -> None:
    from selfmcp_installer.provision.release import shipped_key

    bundle = _wheel_layout(tmp_path) / "_deploy"
    assert shipped_key(bundle) == shipped_key(BUNDLE)
    assert shipped_key(bundle) == (REPO / "deploy/release-keys/release.pub").read_text()
