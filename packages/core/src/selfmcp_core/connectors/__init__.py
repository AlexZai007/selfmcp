"""Connector manifest, trust, ``server.json`` import and offline inference (M2a WS-C1).

Pure Python with no network access, shared by the server and the installer.
See README.md in this folder and ARCH §4.2-§4.4a, §4.14.
"""

from selfmcp_core.connectors.dockeropts import DockerOptionRejected, DockerRun, parse_docker_run
from selfmcp_core.connectors.hints import GatedManifest, Proposal, ToolHints, gate
from selfmcp_core.connectors.infer import (
    EMPTY_CATALOG,
    InferCatalog,
    Inference,
    InferResult,
    SecretFinding,
    infer,
)
from selfmcp_core.connectors.manifest import (
    SCHEMA_ID,
    Manifest,
    ManifestInvalid,
    json_schema,
    manifest_hash,
    parse_manifest,
)
from selfmcp_core.connectors.secretscan import is_secret, secret_name, secret_value_reason
from selfmcp_core.connectors.serverjson import (
    ServerJsonExport,
    ServerJsonImport,
    from_server_json,
    to_server_json,
)
from selfmcp_core.connectors.supersedes import SupersedeMatch, SupersedesIndex
from selfmcp_core.connectors.trust import (
    EMPTY_RELEASE,
    ReleaseDigests,
    TrustDecision,
    derive_trust,
    explain_trust,
    is_trusted,
)

__all__ = [
    "EMPTY_CATALOG",
    "EMPTY_RELEASE",
    "SCHEMA_ID",
    "DockerOptionRejected",
    "DockerRun",
    "GatedManifest",
    "InferCatalog",
    "InferResult",
    "Inference",
    "Manifest",
    "ManifestInvalid",
    "Proposal",
    "ReleaseDigests",
    "SecretFinding",
    "ServerJsonExport",
    "ServerJsonImport",
    "SupersedeMatch",
    "SupersedesIndex",
    "ToolHints",
    "TrustDecision",
    "derive_trust",
    "explain_trust",
    "from_server_json",
    "gate",
    "infer",
    "is_secret",
    "is_trusted",
    "json_schema",
    "manifest_hash",
    "parse_docker_run",
    "parse_manifest",
    "secret_name",
    "secret_value_reason",
    "to_server_json",
]
