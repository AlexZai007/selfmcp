"""Finding and Redaction contracts (ADR 0061)."""

import json
from pathlib import Path

import pytest

from selfmcp_installer.contracts import (
    Detection,
    Finding,
    FindingInvalid,
    Redaction,
    RedactionError,
    RedactionMap,
    apply,
    infer_entry,
    precision_recall,
    restore,
)
from selfmcp_installer.testing.planted import planted_value

pytestmark = pytest.mark.m5

P = Path("/fixture/home/.claude.json")


def entry_finding(entry, name="docs"):
    return Finding("mcp_entry", P, "macos", {"client": "claude_code", "name": name,
                                            "scope": "user", "entry": entry},
                   "may_contain_secrets")


def test_required_payload_and_kinds():
    with pytest.raises(FindingInvalid):
        Finding("mcp_entry", P, "macos", {"client": "claude_code"}, "may_contain_secrets")
    with pytest.raises(FindingInvalid):
        Finding("mcp_entry", P, "macos", {"client": "vscode", "name": "x", "scope": "user",
                                         "entry": {}}, "secret")
    with pytest.raises(FindingInvalid, match="sensitivity"):
        Finding("mcp_entry", P, "macos", {"client": "cursor", "name": "x", "scope": "cursor",
                                         "entry": {"command": "npx"}})
    with pytest.raises(FindingInvalid, match="no content"):
        Finding("excluded", P, "macos", {"reason": "transcript", "text": "..."})
    with pytest.raises(FindingInvalid, match="JSON"):
        Finding("claude_md", P, "macos", {"when": object()})


def test_read_only_kinds():
    assert Finding("project_mcp_config", P, "windows", {"servers": ["a"]}).read_only
    assert Finding("excluded", P, "windows", {"reason": "codex session"}).read_only
    assert not Finding("claude_md", P, "windows").read_only


def test_payload_hidden_and_public_view_has_no_values():
    key = planted_value("generic_key", "finding")
    f = entry_finding({"url": f"https://mcp.example.com/mcp?api_key={key}"})
    assert key not in repr(f)
    pub = json.dumps(f.public())
    assert key not in pub and '"name": "docs"' in pub
    assert f.client == "claude_code"


def test_infer_entry_owner_channel_keeps_values_out_of_the_draft():
    key = planted_value("generic_key", "infer")
    f = entry_finding({"type": "http", "url": "https://mcp.example.com/mcp",
                       "headers": {"X-Api-Key": key}})
    inf = infer_entry(f).single
    assert inf.outcome == "draft"
    assert key in inf.owner_values.values()
    assert key not in json.dumps(inf.public())
    assert str(P) in inf.secrets[0].origin
    with pytest.raises(FindingInvalid):
        infer_entry(Finding("claude_md", P, "macos"))


# ------------------------------------------------------------------ redaction

PW = planted_value("password", "redaction")  # built at runtime (gitleaks)
TEXT = f"Паспорт: 45 06 123456\npassword: {PW}\nok\n"


def red(original, ref, text=TEXT, path="Personal/Documents.md"):
    return Redaction(path, text.index(original), original, ref)


def test_apply_restore_round_trip():
    rs = [red(PW, "migration/secret-002"),
          red("45 06 123456", "migration/document-001")]
    out = apply(TEXT, rs)
    assert "123456" not in out and PW not in out
    assert "«vault:migration/document-001»" in out
    assert restore(out, rs) == TEXT


def test_apply_refuses_bad_input():
    a = red("45 06 123456", "migration/a")
    with pytest.raises(RedactionError, match="overlapping"):
        apply(TEXT, [a, Redaction(a.path, a.offset + 3, "06 1", "migration/b")])
    with pytest.raises(RedactionError, match="changed"):
        apply(TEXT.replace("45", "46"), [a])
    with pytest.raises(RedactionError, match="several files"):
        apply(TEXT, [a, red(PW, "migration/c", path="Other.md")])


@pytest.mark.parametrize("path", ["/abs.md", "C:/x.md", "a\\b.md", "../x.md", "a//b.md", ""])
def test_paths_are_relative_posix(path):
    with pytest.raises(RedactionError):
        Redaction(path, 0, "x", "migration/a")


def test_vault_ref_rules():
    with pytest.raises(RedactionError):
        Redaction("a.md", 0, "secret", "Bad Title")
    with pytest.raises(RedactionError, match="must not contain"):
        Redaction("a.md", 0, "abc123", "migration/abc123")
    assert "abc" not in repr(Redaction("a.md", 0, "abc", "migration/x"))


def test_map_round_trip():
    m = RedactionMap((red("45 06 123456", "migration/a"),
                      red(PW, "migration/b")))
    back = RedactionMap.from_vault_json(m.to_vault_json())
    assert back == m and back.paths() == ["Personal/Documents.md"]
    with pytest.raises(RedactionError):
        RedactionMap.from_vault_json(json.dumps({"schema": "other"}))


def test_detection_rules():
    with pytest.raises(RedactionError, match="report-only"):
        Detection("a.md", 0, 40, "high_entropy", "entropy")
    d = Detection("a.md", 3, 4, "card", "validator")
    assert d.end == 7
    with pytest.raises(RedactionError):
        Detection("a.md", 0, 4, "identity_document", "image_ocr", score=1.5)


def test_precision_recall():
    truth = [("a", "1"), ("a", "2"), ("b", "3")]
    assert precision_recall(truth, truth) == (1.0, 1.0)
    p, r = precision_recall([("a", "1"), ("x", "9")], truth)
    assert p == 0.5 and r == pytest.approx(1 / 3)
    assert precision_recall([], []) == (1.0, 1.0)
