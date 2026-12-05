"""Reviewed plan → vault items, redacted texts and the redaction map (ARCH §13.6)."""

import re
from pathlib import Path

import pytest

from selfmcp_installer.contracts import RedactionError, RedactionMap
from selfmcp_installer.contracts.redaction import REDACTION_MAP_REF, VAULT_REF
from selfmcp_installer.filter import run_filter
from selfmcp_installer.redaction import (
    FileChanged,
    NotReviewed,
    build,
    restore_all,
    restore_text,
)
from selfmcp_installer.scan import HostReader, scan
from selfmcp_installer.testing import materialize

pytestmark = [pytest.mark.m5, pytest.mark.fixtures]


def _raw(p):
    """File text without newline translation (offsets are raw characters)."""
    with open(p, encoding="utf-8", newline="") as fh:
        return fh.read()


@pytest.fixture(scope="module")
def bundle(home):
    fx, reader, res = home
    plan = run_filter(res, reader)
    return fx, plan, build(plan, reader)


def test_every_moved_value_leaves_the_text(bundle):
    fx, _plan, b = bundle
    redacted = "\n".join(b.texts.values())
    for p in fx.planted("detect"):
        assert fx.values[p["id"]] not in redacted, p["id"]
    assert "vaults/Journal/2026-01-06.md" not in b.texts  # entropy-only stays (O20)
    assert "«vault:migration/" in redacted


def test_items_generic_titles_one_per_value(bundle):
    fx, _, b = bundle
    secrets = [i for i in b.items if i.kind == "secret"]
    values = [i.value for i in secrets]
    assert len(values) == len(set(values))
    assert set(values) == {fx.values[p["id"]] for p in fx.planted("detect")}
    for i in b.items:
        assert VAULT_REF.match(i.ref) and re.fullmatch(r"migration/[a-z-]+-\d+", i.ref)
        if i.value:
            assert i.value not in i.ref and i.value not in repr(i)
    # client MCP configs are no filter input (ADR 0103): their values go to the vault
    # through the MCP migration, never as note redactions
    for p in fx.planted("migrate"):
        assert fx.values[p["id"]] not in values, p["id"]
    assert not [s for i in secrets for s in i.sources if s.endswith((".json", ".toml"))
                and "settings.json" not in s]
    docs = [i for i in b.items if i.kind == "document"]
    assert [Path(i.file).name for i in docs] == ["passport-scan.png"]
    assert b.documents == [d.sources[0] for d in docs]
    assert b.map_ref == REDACTION_MAP_REF


def test_restore_is_exact_and_map_round_trips(bundle):
    _, plan, b = bundle
    originals = {f.rel: _raw(Path(f.path)) for f in plan.files
                 if f.rel in b.texts}
    assert restore_all(b.texts, b.map) == originals
    stored = RedactionMap.from_vault_json(b.map.to_vault_json())
    assert stored == b.map
    rel = sorted(b.texts)[0]
    assert restore_text(rel, b.texts[rel], stored) == originals[rel]
    assert stored.paths() == sorted(b.texts)


def test_file_changed_after_review_is_refused(tmp_path):
    fx = materialize("macos", tmp_path / "fx", images=False)
    rd = HostReader(os="macos")
    plan = run_filter(scan("macos", fx.env, reader=rd), rd)
    f = fx.path("home/Documents/Notes/Finance/Accounts.md")
    f.write_text(f.read_text(encoding="utf-8") + "\nnew line\n", encoding="utf-8")
    with pytest.raises(FileChanged, match="rescan"):
        build(plan, rd)
    assert issubclass(FileChanged, RedactionError)


def test_unticked_value_stays_and_ticked_report_only_moves(tmp_path):
    fx = materialize("macos", tmp_path / "fx", images=False)
    rd = HostReader(os="macos")
    plan = run_filter(scan("macos", fx.env, reader=rd), rd)
    card = next(h for h in plan.hits() if h.detection.kind == "card")
    ro = next(h for h in plan.hits() if h.detection.report_only)
    ids = {h.id for h in plan.hits() if h.move} - {card.id} | {ro.id}
    b = build(plan.with_choices(ids), rd)
    accounts = b.texts["vaults/Notes/Finance/Accounts.md"]
    assert fx.values["notes_card"] in accounts
    journal = b.texts["vaults/Journal/2026-01-06.md"]
    assert fx.values["journal_entropy"] not in journal
    with pytest.raises(ValueError, match="unknown review ids"):
        plan.with_choices({"d99999"})


def test_crlf_file_round_trip(tmp_path):
    fx = materialize("windows", tmp_path / "fx", images=False)
    f = fx.path("Users/sam/OneDrive/Documents/Notes/Personal/Documents.md")
    f.write_bytes(f.read_bytes().replace(b"\n", b"\r\n"))
    rd = HostReader(os="windows", placeholder=fx.is_placeholder)
    plan = run_filter(scan("windows", fx.env, reader=rd), rd)
    b = build(plan, rd)
    rel = "vaults/Notes/Personal/Documents.md"
    assert "\r\n" in b.texts[rel] and fx.values["notes_snils"] not in b.texts[rel]
    with open(f, encoding="utf-8", newline="") as fh:
        assert restore_text(rel, b.texts[rel], b.map) == fh.read()


# ------------------------------------------------------------------ upload gate

def test_upload_gate_unknown_skipped_and_changed_files(tmp_path):
    fx = materialize("macos", tmp_path / "fx", images=False)
    rd = HostReader(os="macos")
    res = scan("macos", fx.env, reader=rd)
    big = fx.path("home/Documents/Notes/Projects/Garden.md")
    plan = run_filter(res, HostReader(os="macos", denied=[big]))  # refused: skipped
    skipped = "vaults/Notes/Projects/Garden.md"
    assert skipped in plan.skipped
    b = build(plan, rd)
    with pytest.raises(NotReviewed, match="skipped"):
        b.redacted(skipped, _raw(big))
    assert not b.allowed(skipped)
    with pytest.raises(NotReviewed, match="not reviewed"):
        b.redacted("vaults/Notes/New note.md", "added after the review\n")
    assert not b.allowed("vaults/Notes/New note.md")
    # a reviewed file without moved values: unchanged goes up as is, changed is refused
    plain = next(f for f in plan.files if not any(h.move for h in f.hits))
    text = _raw(Path(plain.path))
    assert b.allowed(plain.rel) and b.redacted(plain.rel, text) == text
    with pytest.raises(FileChanged):
        b.redacted(plain.rel, text + "\nkey added later\n")
    moved = next(rel for rel in b.texts)
    original = _raw(Path(next(f.path for f in plan.files if f.rel == moved)))
    assert b.redacted(moved, original) == b.texts[moved]


def test_build_refuses_a_changed_file_without_moved_values(tmp_path):
    fx = materialize("macos", tmp_path / "fx", images=False)
    rd = HostReader(os="macos")
    plan = run_filter(scan("macos", fx.env, reader=rd), rd)
    plain = next(f for f in plan.files if not any(h.move for h in f.hits))
    p = Path(plain.path)
    p.write_text(_raw(p) + "\napi_key: added after the review\n", encoding="utf-8")
    with pytest.raises(FileChanged, match="rescan"):
        build(plan, rd)


def test_image_gate(bundle):
    fx, plan, b = bundle
    kept = [r for r, _h in plan.image_hashes if r not in b.documents]
    assert kept and all(b.allowed(r) for r in kept)
    for d in b.documents:
        assert not b.allowed(d)
    row = next(r for r in fx.expected["images"] if r["generator"] == "photo")
    rel = "vaults/Notes/Attachments/" + Path(row["file"]).name
    data = fx.path(row["file"]).read_bytes()
    assert b.image_allowed(rel, data) and not b.image_allowed(rel, data + b"x")
    assert not b.image_allowed("vaults/Notes/Attachments/unknown.png", data)
