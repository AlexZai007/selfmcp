"""The offline data the migration infers against (ARCH §4.14 (5), §13.5).

``load_catalog`` reads curated manifests (``catalog/connectors/*.yaml``, review records
``*.catalog.yaml`` skipped), first-party connector manifests
(``connectors/<id>/selfmcp.connector.yaml``, the ``supersedes`` source), the local-only
data (``catalog/local-only``: known ``placement: device`` packages and the placement
signals, ADR 0085) from folders, and an optional cached registry snapshot (JSON list of
``server.json`` docs). The installer gets these folders from the server it just
provisioned or from its own package data (see the module README); inference itself
never opens a connection.
"""

from __future__ import annotations

import json
from pathlib import Path

from selfmcp_core.connectors.infer import InferCatalog
from selfmcp_core.connectors.manifest import Manifest, parse_manifest
from selfmcp_core.connectors.placement import load_local_only


def _manifests(paths: list[Path]) -> list[Manifest]:
    return [parse_manifest(p.read_text(encoding="utf-8")) for p in paths]


def load_catalog(curated_dir: Path | None = None, connectors_dir: Path | None = None,
                 snapshot_file: Path | None = None,
                 local_only_dir: Path | None = None) -> InferCatalog:
    curated: list[Manifest] = []
    installed: list[Manifest] = []
    if curated_dir is not None and curated_dir.is_dir():
        curated = _manifests(sorted(p for p in curated_dir.glob("*.yaml")
                                    if not p.name.endswith(".catalog.yaml")))
    if connectors_dir is not None and connectors_dir.is_dir():
        installed = _manifests(sorted(
            p / "selfmcp.connector.yaml" for p in connectors_dir.iterdir()
            if not p.name.startswith(("_", ".")) and (p / "selfmcp.connector.yaml").is_file()))
    snapshot: list[dict[str, object]] = []
    if snapshot_file is not None and snapshot_file.is_file():
        data = json.loads(snapshot_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            snapshot = [d for d in data if isinstance(d, dict)]
    local_only, signals = load_local_only(local_only_dir)
    return InferCatalog(curated=curated, snapshot=snapshot, installed=installed,
                        local_only=local_only, signals=signals)
