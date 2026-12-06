"""The release metadata step (tools/release.py, ADR 0076): build refuses what the updater
would refuse, sign/verify round trip with a key made at test time, the workflow never
signs, no key is committed, third-party images are mirrored by digest."""

from __future__ import annotations

import importlib.util
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.m6


def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("selfmcp_release_tool",
                                                  ROOT / "tools" / "release.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    code = tool().main(args)
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def images(tmp: Path, **override: str) -> Path:
    d = {c: f"ghcr.io/selfmcp-test/{c}@sha256:{'a' * 64}"
         for c in ("app", "vaultd", "orchestrator", "updater")}
    d.update(override)
    p = tmp / "images.json"
    p.write_text(json.dumps(d))
    return p


def build_args(tmp: Path, **kw: str) -> list[str]:
    a = {"--version": "0.2.0", "--seq": "2", "--images": str(images(tmp)), "--min-from": "0",
         "--previous-head": "0009_m5_tool_call_write_key", "--out": str(tmp / "release.json")}
    a.update(kw)
    return ["build", *[x for kv in a.items() for x in kv]]


def test_build_sign_verify_round_trip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, keys = run(["keygen", "--out-dir", str(tmp_path / "k")], capsys)
    assert code == 0 and Path(keys["seed"]).stat().st_size > 0
    (tmp_path / "notes.md").write_text("Fixes notes search.\n")
    code, out = run(build_args(tmp_path, **{"--changelog": str(tmp_path / "notes.md")}),
                    capsys)
    assert code == 0, out
    assert out["migration_head"] == "0010_m6_ops_history" or out["migration_head"] > "0010"
    rel = json.loads((tmp_path / "release.json").read_text())
    assert rel["schema"] == "selfmcp.release/v1" and rel["changelog"] == "Fixes notes search."
    exp = datetime.fromisoformat(rel["expires_at"].replace("Z", "+00:00"))
    pub = datetime.fromisoformat(rel["published_at"].replace("Z", "+00:00"))
    assert exp - pub == timedelta(days=14)
    sig = tmp_path / "release.json.minisig"
    code, _ = run(["sign", "--release", str(tmp_path / "release.json"), "--seed-file",
                   keys["seed"], "--out", str(sig)], capsys)
    assert code == 0 and "trusted comment: seq:2" in sig.read_text()
    code, out = run(["verify", "--release", str(tmp_path / "release.json"), "--signature",
                     str(sig), "--key", keys["public"]], capsys)
    assert code == 0 and out["seq"] == 2
    (tmp_path / "release.json").write_bytes((tmp_path / "release.json").read_bytes() + b" ")
    code, out = run(["verify", "--release", str(tmp_path / "release.json"), "--signature",
                     str(sig), "--key", keys["public"]], capsys)
    assert code == 1 and "does not match" in out["error"]


@pytest.mark.parametrize(("override", "error"), [
    ({"app": "ghcr.io/selfmcp-test/app:latest"}, "pinned"),
    ({"app": ""}, "pinned"),
])
def test_build_refuses_tags(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                            override: dict[str, str], error: str) -> None:
    args = build_args(tmp_path)
    args[args.index("--images") + 1] = str(images(tmp_path, **override))
    code, out = run(args, capsys)
    assert code == 1 and error in out["error"]
    assert not (tmp_path / "release.json").exists()


def test_build_refuses_long_validity_and_bad_min_from(tmp_path: Path,
                                                      capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(build_args(tmp_path, **{"--valid-days": "31"}), capsys)
    assert code == 1 and "30 days" in out["error"]
    code, out = run(build_args(tmp_path, **{"--min-from": "2"}), capsys)
    assert code == 1 and "min_from" in out["error"]


def test_build_refuses_non_expand_only_migrations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    from selfmcp_core.db import expand_only

    monkeypatch.setattr(expand_only, "check_after",
                        lambda head, *a, **k: ["0011_x.py:3: op.drop_table"])
    code, out = run(build_args(tmp_path), capsys)
    assert code == 1 and "not expand-only" in out["error"]


def test_published_in_the_past_for_the_e2e(tmp_path: Path,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    when = (datetime.now(UTC) - timedelta(days=4)).isoformat()
    code, out = run(build_args(tmp_path, **{"--published-at": when}), capsys)
    assert code == 0, out


def test_mirror_plan_keeps_digests(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, plan = run(["mirror-plan", "--third-party", str(ROOT / "deploy" / "release-images.json"),
                      "--owner", "Example-Owner"], capsys)
    assert code == 0
    for comp, step in plan.items():
        digest = step["from"].split("@", 1)[1]
        assert step["to"].endswith("@" + digest), comp
        assert step["to"].startswith("ghcr.io/example-owner/mirror/")
    p = tmp_path / "tp.json"
    p.write_text(json.dumps({"postgres": "pgvector/pgvector:0.8.1-pg16"}))
    code, out = run(["mirror-plan", "--third-party", str(p), "--owner", "o"], capsys)
    assert code == 1 and "digest" in out["error"]


def test_release_workflow_signs_only_in_ci_with_the_secret() -> None:
    """ADR 0106: the workflow signs with the SELFMCP_RELEASE_KEY secret, which only the
    signing step sees; the seed file is removed and the signature is checked against
    the committed public key before anything is published."""
    wf = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert "attest-build-provenance" in wf  # SLSA provenance per image (public repo)
    assert "mirror-plan" in wf and "crane copy" in wf  # GHCR mirroring
    assert "release.py build" in wf and "release.py sign" in wf
    assert wf.count("secrets.SELFMCP_RELEASE_KEY") == 1
    sign = wf[wf.index("Sign with the release key"):wf.index("Feed image")]
    assert "secrets.SELFMCP_RELEASE_KEY" in sign and "umask 077" in sign
    assert "release.py verify" in sign and "deploy/release-keys/release.pub" in sign
    assert re.search(r"(shred -u|rm -f) \"\$RUNNER_TEMP/release.seed\"", sign)
    assert wf.index("Sign with the release key") < wf.index("Feed image") \
        < wf.index("- name: GitHub Release")
    for name in ("resign.yml",):
        other = (ROOT / ".github" / "workflows" / name).read_text()
        assert other.count("secrets.SELFMCP_RELEASE_KEY") == 1 and "release.py verify" in other
    for name in ("ci.yml", "publish.yml"):
        assert "SELFMCP_RELEASE_KEY" not in (ROOT / ".github" / "workflows" / name).read_text()


def test_the_committed_public_key_is_a_release_key() -> None:
    from selfmcp_core.contracts.releases import parse_public_key

    text = (ROOT / "deploy" / "release-keys" / "release.pub").read_text("utf-8")
    assert "TEST" not in text
    parse_public_key(text)


def test_tag_info_and_notes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["tag-info", "v0.1.0-beta.1"], capsys)[1] == {
        "version": "0.1.0b1", "channel": "alpha", "prerelease": True}
    assert run(["tag-info", "v1.0.0"], capsys)[1]["channel"] == "stable"
    assert run(["tag-info", "1.0.0"], capsys)[0] == 1
    log = tmp_path / "CHANGELOG.md"
    log.write_text("# Changelog\n\n## v0.2.0\n\n- b\n\n## v0.1.0\n\n- a\n")
    code, _ = run(["notes", "--tag", "v0.2.0", "--changelog", str(log),
                     "--out", str(tmp_path / "n.md")], capsys)
    assert code == 0 and (tmp_path / "n.md").read_text() == "- b\n"
    assert run(["notes", "--tag", "v0.3.0", "--changelog", str(log),
                "--out", str(tmp_path / "n.md")], capsys)[0] == 1


def test_first_release_and_resign(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = build_args(tmp_path)
    for flag in ("--seq", "--previous-head"):
        i = base.index(flag)
        del base[i:i + 2]
    code, out = run([*base, "--first"], capsys)
    assert code == 0 and out["seq"] == 1, out
    rel = json.loads((tmp_path / "release.json").read_text())
    code, out = run(["resign", "--release", str(tmp_path / "release.json"), "--out",
                     str(tmp_path / "again.json")], capsys)
    assert code == 0, out
    again = json.loads((tmp_path / "again.json").read_text())
    assert again["seq"] == rel["seq"] and again["images"] == rel["images"]
    assert again["expires_at"] >= rel["expires_at"]


def test_no_signing_key_is_committed() -> None:
    folder = ROOT / "deploy" / "release-keys"
    names = sorted(p.name for p in folder.iterdir())
    assert "README.md" in names and "release.pub" in names
    for p in folder.iterdir():
        text = p.read_text(errors="replace")
        assert "secret key" not in text.lower() or p.name == "README.md"
        assert not re.search(r"^RWQ", text, re.M), p.name  # minisign secret key prefix
        assert not re.search(r"^[0-9a-f]{64} [0-9a-f]{16}$", text, re.M), p.name  # a seed


def test_build_fills_digests_and_they_verify(tmp_path: Path,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    code, keys = run(["keygen", "--out-dir", str(tmp_path / "k")], capsys)
    a, b = tmp_path / "connectors.json", tmp_path / "catalog.json"
    a.write_text(json.dumps({"connectors": {"mail": "b" * 64}}))
    b.write_text(json.dumps({"catalog": {"fs": "sha512-x"}, "catalog_manifests": {"fs": "c" * 64}}))
    code, out = run([*build_args(tmp_path, **{"--digests": str(a)}), "--digests", str(b)],
                    capsys)
    assert code == 0, out
    assert out["digests"] == {"connectors": 1, "catalog": 1, "catalog_manifests": 1}
    rel = json.loads((tmp_path / "release.json").read_text())
    assert rel["digests"]["connectors"] == {"mail": "b" * 64}
    assert rel["digests"]["catalog_manifests"] == {"fs": "c" * 64}
    sig = tmp_path / "release.json.minisig"
    run(["sign", "--release", str(tmp_path / "release.json"), "--seed-file", keys["seed"],
         "--out", str(sig)], capsys)
    code, out = run(["verify", "--release", str(tmp_path / "release.json"), "--signature",
                     str(sig), "--key", keys["public"]], capsys)
    assert code == 0, out
    b.write_text(json.dumps({"connectors": {"mail": "d" * 64}}))
    code, out = run([*build_args(tmp_path, **{"--digests": str(a)}), "--digests", str(b)],
                    capsys)
    assert code == 1 and "differs" in out["error"]


def test_build_derives_seq_and_head_from_the_previous_release(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(build_args(tmp_path), capsys)
    assert code == 0, out
    prev = tmp_path / "prev.json"
    (tmp_path / "release.json").rename(prev)
    base = build_args(tmp_path)
    for flag in ("--seq", "--previous-head"):
        i = base.index(flag)
        del base[i:i + 2]
    code, out = run([*base, "--previous", str(prev)], capsys)
    assert code == 0 and out["seq"] == 3, out
    code, out = run([*base, "--previous", str(prev), "--seq", "2"], capsys)
    assert code == 1 and "not after" in out["error"]  # a reused seq
    code, out = run([*base, "--previous", str(prev), "--previous-head", "0001_m1_schema"],
                    capsys)
    assert code == 1 and "migration_head" in out["error"]
    i = base.index("--min-from")
    base[i + 1] = "3"
    code, out = run([*base, "--previous", str(prev)], capsys)
    assert code == 1 and "strand" in out["error"]
    code, out = run(base, capsys)
    assert code == 1 and "--previous" in out["error"]


def test_release_workflow_builds_each_image_from_its_own_dockerfile() -> None:
    wf = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert "packages/vaultd/Dockerfile" in wf
    assert "vaultd|orchestrator" not in wf  # vaultd is never the app image
    matrix = re.search(r"component: \[([^\]]*)\]", wf)
    assert matrix and "backup" in matrix[1] and "orchestrator" not in matrix[1]
    # every action is pinned by commit (the job holds packages: write and id-token: write)
    for ref in re.findall(r"uses: (\S+)", wf):
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref
    from selfmcp_updater.compose import COMPONENT_ENV

    assert COMPONENT_ENV["backup"] == "SELFMCP_BACKUP_IMAGE"
