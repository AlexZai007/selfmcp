"""Every connector folder is a valid, self-contained connector (PLAN M2a WS-C4).

- each manifest parses with core's parser (WS-C1), except the deliberate trust claims;
- ``source.path`` points at its own folder, the lockfile exists, ids are unique;
- Python connectors import only the standard library, ``selfmcp_connector_sdk``, ``mcp``
  and their own declared dependencies (ARCH §4.15), never ``selfmcp_core``/``selfmcp_server``;
- fixtures use only reserved example names and documentation addresses. The one exception
  (ADR 0038 #13): a connector may name its service's published network ranges as CIDR
  egress entries in its manifest; addresses inside those ranges are allowed in that
  connector's folder only.
"""

from __future__ import annotations

import ast
import ipaddress
import re
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
EXPECTED_CLAIMS = {"_fixtures/claims-first-party/selfmcp.connector.yaml",
                   "_fixtures/claims-first-party/variants/claim-first-party-flag.yaml",
                   "_fixtures/claims-first-party/variants/claim-publisher-verified.yaml",
                   "_fixtures/claims-first-party/variants/claim-source-trust.yaml",
                   "_fixtures/claims-first-party/variants/claim-x-extension.yaml"}
EXPECTED_DIRS = {"_templates/python", "_templates/node", "_fixtures/echo-service",
                 "_fixtures/multi-step-login", "_fixtures/event-burst",
                 "_fixtures/hostile-bridge", "_fixtures/phishing-setup",
                 "_fixtures/claims-first-party", "_fixtures/needs-home-dir",
                 "_fixtures/postinstall-pkg", "mail", "telegram"}


def manifests() -> list[Path]:
    return sorted(p for p in ROOT.rglob("*.yaml")
                  if not {"node_modules", ".venv"} & set(p.parts) and p.name != "providers.yaml"
                  and (p.name == "selfmcp.connector.yaml" or "variants" in p.parts))


def connector_dirs() -> list[Path]:
    return sorted(p.parent for p in manifests() if p.name == "selfmcp.connector.yaml")


def rel(p: Path) -> str:
    return p.relative_to(ROOT).as_posix()


def test_all_expected_connectors_exist() -> None:
    assert {rel(d) for d in connector_dirs()} == EXPECTED_DIRS
    for d in connector_dirs():
        readme = d / "README.md"
        assert readme.is_file(), f"{rel(d)} has no README"
        assert len(readme.read_text().splitlines()) <= 30, f"{rel(d)}/README.md > 30 lines"


@pytest.mark.parametrize("path", manifests(), ids=rel)
def test_manifest_parses_with_core(path: Path) -> None:
    mod = pytest.importorskip("selfmcp_core.connectors.manifest")
    if rel(path) in EXPECTED_CLAIMS:
        with pytest.raises(mod.ManifestInvalid) as exc:
            mod.parse_manifest(path.read_text())
        # must be refused *as a trust claim*, not merely as an unknown key
        assert exc.value.trust_claim is True, exc.value.errors
        return
    m = mod.parse_manifest(path.read_text())
    assert m.id.startswith(("fx-", "example", "mail", "telegram"))


@pytest.mark.parametrize("d", connector_dirs(), ids=rel)
def test_source_and_lock(d: Path) -> None:
    data = yaml.safe_load((d / "selfmcp.connector.yaml").read_text())
    src = data["source"]
    if src["kind"] == "local":
        assert src["path"] == f"connectors/{rel(d)}"
        assert (d / src["lock"]).is_file(), f"{rel(d)}: lockfile {src['lock']} missing"
    else:  # postinstall-pkg is published to the local npm registry by WS-C2 tests
        assert src["kind"] == "npm" and (d / "package" / "package.json").is_file()


def test_ids_unique() -> None:
    ids = [yaml.safe_load((d / "selfmcp.connector.yaml").read_text())["id"]
           for d in connector_dirs()]
    assert len(ids) == len(set(ids))


def _declared(d: Path) -> set[str]:
    deps = tomllib.loads((d / "pyproject.toml").read_text())["project"]["dependencies"]
    names = {re.split(r"[<>=!~\[ ;]", x, maxsplit=1)[0].lower().replace("-", "_")
             for x in deps}
    return names | {"yaml"} if "pyyaml" in names else names


def _imports(py: Path) -> set[str]:
    tree = ast.parse(py.read_text())
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module.split(".")[0])
    return out


@pytest.mark.parametrize("d", [d for d in connector_dirs() if (d / "pyproject.toml").is_file()],
                         ids=rel)
def test_python_imports_allowed(d: Path) -> None:
    own = {p.name for p in (d / "src").iterdir() if p.is_dir()}
    allowed = set(sys.stdlib_module_names) | own | _declared(d) | {"mcp"}
    for py in (d / "src").rglob("*.py"):
        bad = _imports(py) - allowed
        assert not bad, f"{py.relative_to(ROOT)} imports {sorted(bad)}"
        assert not {"selfmcp_core", "selfmcp_server"} & _imports(py)


_IPV4 = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d.])")
_DOC_V4 = ("192.0.2.", "198.51.100.", "203.0.113.", "127.", "0.0.0.0")
_EMAIL = re.compile(r"[\w.+-]+@((?:[\w-]+\.)+[A-Za-z]{2,})\b")
_OK_MAIL_DOMAINS = (".test", ".example", ".invalid", "example.org", "example.com",
                    "example.net", "example.test")


def _text_files() -> list[Path]:
    out = []
    for p in ROOT.rglob("*"):
        if (p.is_file() and not {"node_modules", ".venv", "__pycache__"} & set(p.parts)
                and p.suffix in
                {".py", ".js", ".yaml", ".json", ".md", ".toml"}
                and p.name not in {"package-lock.json"}):
            out.append(p)
    return out


def _published_ranges(d: Path) -> list[ipaddress.IPv4Network]:
    """The CIDR egress entries of a first-party connector's manifest (public service ranges)."""
    net = yaml.safe_load((d / "selfmcp.connector.yaml").read_text()).get("network") or {}
    out = []
    for entry in net.get("hosts") or []:
        if isinstance(entry, str) and "/" in entry and "{" not in entry:
            n = ipaddress.ip_network(entry)
            assert n.version == 4 and n.is_global and n.prefixlen >= 20, f"{rel(d)}: {entry}"
            out.append(n)
    return out


def _in_ranges(ip: str, ranges: list[ipaddress.IPv4Network]) -> bool:
    try:
        return any(ipaddress.ip_address(ip) in n for n in ranges)
    except ValueError:
        return False


def test_no_real_addresses_in_fixtures() -> None:
    first_party = [d for d in connector_dirs() if not rel(d).startswith("_")]
    ranges = {d: _published_ranges(d) for d in first_party}
    for p in _text_files():
        text = p.read_text(errors="replace")
        own = next((r for d, r in ranges.items() if d in p.parents), [])
        for m in _IPV4.finditer(text):
            ip = m.group(0)
            assert ip.startswith(_DOC_V4) or ip.count(".") != 3 or \
                all(int(x) < 10 for x in ip.split(".")) or _in_ranges(ip, own), \
                f"{rel(p)}: address {ip}"
        for m in _EMAIL.finditer(text):
            dom = m.group(1).lower()
            assert dom.endswith(_OK_MAIL_DOMAINS), f"{rel(p)}: e-mail domain {dom}"
