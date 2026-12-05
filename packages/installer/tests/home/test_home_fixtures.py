"""The synthetic homes are complete and agree with their ``expected.yaml`` (ADR 0061).

These tests check the fixture, not the installer: the scanner, filter and migration
workstreams test themselves against the same ground truth.
"""

import json
import re
import tomllib
from pathlib import Path

import pytest
from PIL import Image

from selfmcp_core.connectors.infer import InferCatalog, infer
from selfmcp_core.connectors.manifest import parse_manifest
from selfmcp_core.connectors.placement import load_local_only
from selfmcp_core.contracts.devices import safe_fact_value
from selfmcp_installer.contracts import Finding, infer_entry, precision_recall
from selfmcp_installer.paths import excluded_by, resolve
from selfmcp_installer.testing import fixtures_root, load_expected, materialize
from selfmcp_installer.testing.images import ID1_SIZE, PASSPORT_SIZE
from selfmcp_installer.testing.planted import GENERATORS, SECRET_KIND, iban_ok, luhn_ok

pytestmark = [pytest.mark.m5, pytest.mark.fixtures]

OSES = ["macos", "windows"]
REPO = fixtures_root().parents[2]


@pytest.fixture(scope="module", params=OSES)
def fx(request, tmp_path_factory):
    return materialize(request.param, tmp_path_factory.mktemp(request.param) / "fx")


@pytest.fixture(scope="module")
def catalog():
    curated = [parse_manifest(p.read_text(encoding="utf-8"))
               for p in sorted((REPO / "catalog" / "connectors").glob("*.yaml"))
               if not p.name.endswith(".catalog.yaml")]
    installed = [parse_manifest((REPO / "connectors" / "telegram" /
                                 "selfmcp.connector.yaml").read_text(encoding="utf-8"))]
    local_only, signals = load_local_only(REPO / "catalog" / "local-only")
    return InferCatalog(curated=curated, installed=installed, local_only=local_only,
                        signals=signals)


def files(root: Path):
    return sorted(p for p in root.rglob("*") if p.is_file())


@pytest.mark.parametrize("os_name", OSES)
def test_source_tree_holds_no_secret_shaped_literal(os_name):
    # Prefixes built at runtime so this file itself stays clean for gitleaks.
    prefixes = ["sk" + "-ant-", "sk" + "-proj-", "AK" + "IA", "gh" + "p_", "xo" + "xb-",
                "otpauth://totp/Example:sam?secret=" + "A"]
    for p in files(fixtures_root() / os_name):
        if p.suffix in (".png", ".jpg", ".pdf", ".HEIC"):
            continue
        text = p.read_text(encoding="utf-8")
        for pre in prefixes:
            assert pre not in text, f"{p}: literal secret-shaped value"


def test_planted_kinds_are_known_and_valid():
    for os_name in OSES:
        for row in load_expected(os_name)["planted"]:
            assert row["kind"] in GENERATORS and row["kind"] in SECRET_KIND
            assert row["expect"] in ("detect", "report_only", "excluded", "migrate")
    assert luhn_ok(GENERATORS["card"](__import__("random").Random(1)))
    assert iban_ok(GENERATORS["iban"](__import__("random").Random(1)))


def test_no_template_left_and_configs_parse(fx):
    for p in files(fx.root):
        if p.suffix in (".png", ".jpg", ".pdf", ".HEIC"):
            continue
        text = p.read_text(encoding="utf-8")
        assert not re.search(r"\{\{[a-z:_0-9]+\}\}", text), p
        if p.suffix in (".json", ".canvas"):
            json.loads(text)
        elif p.suffix == ".toml":
            tomllib.loads(text)
        elif p.suffix == ".jsonl":
            for line in text.splitlines():
                json.loads(line)


def test_planted_values_sit_exactly_where_declared(fx):
    texts = {fx.rel(p): p.read_text(encoding="utf-8") for p in files(fx.root)
             if p.suffix not in (".png", ".jpg", ".pdf", ".HEIC")}
    for row in fx.planted():
        value = fx.values[row["id"]]
        where = {rel for rel, t in texts.items() if value in t}
        assert where == set(row["files"]), row["id"]


def test_ground_truth_shape(fx):
    truth = fx.truth()
    assert len(truth) >= 20
    assert precision_recall(truth, truth) == (1.0, 1.0)
    assert {r["expect"] for r in fx.planted()} == {"detect", "report_only", "excluded",
                                                "migrate"}


def test_bait_is_present(fx):
    for b in fx.expected["bait"]:
        assert fx.bait[b["id"]] in fx.path(b["file"]).read_text(encoding="utf-8")


def test_excluded_read_only_and_placeholders(fx):
    for e in fx.expected["excluded"]:
        p = fx.path(e["file"])
        assert p.is_file()
        hit = excluded_by(p, fx.os, fx.env)
        assert hit is not None and hit.source == e["source"]
    for e in fx.planted("excluded"):
        for f in e["files"]:
            assert excluded_by(fx.path(f), fx.os, fx.env) is not None
    for rel in fx.expected["read_only"]:
        assert fx.path(rel).is_file()
    for rel in fx.expected["cloud_placeholders"]:
        assert fx.is_placeholder(fx.path(rel))
    assert (fx.os == "windows") == bool(fx.expected["cloud_placeholders"])


def test_vaults_and_registry(fx):
    reg = next(r for r in resolve(fx.os, fx.env) if r.spec.source == "obsidian_registry")
    (path,) = reg.matches()
    listed = {Path(v["path"]) for v in json.loads(path.read_text("utf-8"))["vaults"].values()}
    for v in fx.expected["vaults"]:
        root = fx.path(v["path"])
        assert root in listed and (root / ".obsidian").is_dir()
        notes = [p for p in files(root) if ".obsidian" not in p.parts
                 and p.suffix in (".md", ".canvas")]
        assert len(notes) == v["notes"], v["name"]


def test_content_matches_the_path_tables(fx):
    found = {r.spec.source: r.matches() for r in resolve(fx.os, fx.env)}
    c = fx.expected["content"]
    assert found["claude_md"] == [fx.path(c["claude_md"])]
    assert [p.name for p in found["claude_skills"]] == c["skills"]
    assert [p.name for p in found["codex_skills"]] == c["codex_skills"]
    assert [p.stem for p in found["claude_agents"]] == c["agents"]
    assert [p.stem for p in found["claude_commands"]] == c["commands"]
    assert sorted(found["claude_memory"]) == sorted(fx.path(m) for m in c["memory"])
    assert found["codex_agents_md"] == [fx.path(c["codex_agents_md"])]


def test_images(fx):
    for img in fx.expected["images"]:
        if img["generator"] == "heic_stub":  # Pillow alone cannot open it, by design
            assert fx.path(img["file"]).read_bytes()[4:12] == b"ftypheic"
            continue
        with Image.open(fx.path(img["file"])) as im:
            if img["generator"] in ("id_card_specimen", "id_card_photo"):
                assert im.size == ID1_SIZE
            elif img["generator"] == "passport_specimen":
                assert im.size == PASSPORT_SIZE
            else:
                assert im.getexif().get(0x010F) == "ExampleCam"
            camera = img["generator"] in ("photo", "id_card_photo")
            assert (im.getexif().get(0x010F) == "ExampleCam") == camera


# ------------------------------------------------------------------ migration truth

def _client_entries(fx):
    """(client, scope, name) -> (config path, entry), read the way the scanner will."""
    found = {r.spec.source: r.matches() for r in resolve(fx.os, fx.env)}
    out = {}
    (cc,) = found["claude_code_config"]
    data = json.loads(cc.read_text("utf-8"))
    for n, e in data["mcpServers"].items():
        out["claude_code", "user", n] = (cc, e)
    for proj in data["projects"].values():
        for n, e in proj.get("mcpServers", {}).items():
            out["claude_code", "project", n] = (cc, e)
    for src in ("claude_desktop_config", "claude_desktop_msix"):
        for p in found.get(src, []):
            for n, e in json.loads(p.read_text("utf-8"))["mcpServers"].items():
                out["claude_desktop", "desktop", n] = (p, e)
    (cur,) = found["cursor_config"]
    for n, e in json.loads(cur.read_text("utf-8"))["mcpServers"].items():
        out["cursor", "cursor", n] = (cur, e)
    (cx,) = found["codex_config"]
    for n, e in tomllib.loads(cx.read_text("utf-8"))["mcp_servers"].items():
        out["codex", "codex", n] = (cx, e)
    (oc,) = found["opencode_config"]
    for n, e in json.loads(oc.read_text("utf-8"))["mcp"].items():
        out["opencode", "opencode", n] = (oc, e)
    return out


def test_every_client_entry_has_a_migration_row(fx):
    rows = {(m["client"], m["scope"], m["name"]) for m in fx.expected["migration"]}
    assert rows == set(_client_entries(fx))


def test_migration_rows_match_offline_inference(fx, catalog):
    entries = _client_entries(fx)
    for m in fx.expected["migration"]:
        path, entry = entries[m["client"], m["scope"], m["name"]]
        f = Finding("mcp_entry", path, fx.os, {"client": m["client"], "name": m["name"],
                                               "scope": m["scope"], "entry": entry},
                    "may_contain_secrets")
        inf = infer_entry(f, catalog).single
        if m.get("unwrap") == "cmd":
            # Raw inference refuses the shell wrapper; WS-Migrate strips `cmd /c` first.
            assert inf.outcome == "rejected"
            unwrapped = {**entry, "command": entry["args"][1], "args": entry["args"][2:]}
            inf = infer(json.dumps({"mcpServers": {m["name"]: unwrapped}}), "owner",
                        catalog=catalog).single
        assert inf.outcome == m["outcome"], m
        assert inf.catalog_id == m.get("catalog_id"), m
        sup = inf.superseded_by.connector_id if inf.superseded_by else None
        assert sup == m.get("superseded_by"), m
        assert sorted(s.slot for s in inf.secrets) == sorted(m.get("secrets", [])), m
        assert m.get("kept", False) == (inf.outcome in ("device_capability", "unsupported"))
        for v in inf.owner_values.values():  # values never reach the draft
            assert v not in json.dumps(inf.public())


def test_drafts_and_facts(fx):
    rows = fx.expected["migration"]
    drafts = sorted({m["name"] for m in rows
                     if m["outcome"] == "draft" and "duplicate_of" not in m})
    assert drafts == fx.expected["drafts"]
    assert fx.expected["offered"] == sorted(
        {m["superseded_by"] for m in rows if m["outcome"] == "superseded"})
    local = sorted(m["name"] for m in rows if m["outcome"] == "device_capability")
    assert sorted(set(local)) == fx.expected["device_facts"]["local_mcps"]
    for key, value in fx.expected["device_facts"].items():
        for v in value if isinstance(value, list) else [value]:
            assert safe_fact_value(v), (key, v)


def test_materialize_is_deterministic_and_refuses_reuse(tmp_path):
    a = materialize("macos", tmp_path / "a", images=False)
    b = materialize("macos", tmp_path / "b", images=False)
    assert a.values == b.values
    c = materialize("macos", tmp_path / "c", seed="other", images=False)
    assert c.values != a.values
    with pytest.raises(ValueError, match="not empty"):
        materialize("macos", tmp_path / "a")
