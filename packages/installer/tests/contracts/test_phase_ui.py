"""Phase protocol, status line and wizard bridge contracts (ADR 0061)."""

import pytest
from pydantic import SecretStr, ValidationError

from selfmcp_installer.contracts import (
    PHASE_ORDER,
    Answers,
    AnswersInvalid,
    Choice,
    Form,
    FormField,
    run_phases,
    status_line,
    validate_answers,
)
from selfmcp_installer.contracts.phase import step
from selfmcp_installer.testing import FakeWizard, ScriptedPhase, UnscriptedForm, new_state

pytestmark = pytest.mark.m5


def phases(**overrides):
    return [overrides.get(p, ScriptedPhase(p)) for p in PHASE_ORDER]


async def test_all_phases_run_to_done():
    ps = phases()
    s = await run_phases(ps, new_state(), FakeWizard())
    assert s.done and status_line(s) == "DONE"
    assert all(p.runs == 1 for p in ps)
    assert all(s.phases[p].attempts == 1 for p in PHASE_ORDER)


async def test_check_true_skips_run():
    scan = ScriptedPhase("scan", satisfied=True)
    s = await run_phases(phases(scan=scan), new_state(), FakeWizard())
    assert scan.runs == 0 and s.phases["scan"].status == "done"


async def test_needs_user_stops_and_resume_continues():
    prov = ScriptedPhase("provision", outcome="needs_user")
    ps = phases(provision=prov)
    s = await run_phases(ps, new_state(), FakeWizard())
    assert status_line(s) == ("NEEDS_USER: open ports 80 and 443 in your provider's "
                              "firewall")
    assert s.phases["owner"].status == "pending"
    assert ps[0].runs == 1
    prov.outcome = "ok"
    s = await run_phases(ps, s, FakeWizard())
    assert s.done
    assert ps[0].runs == 1  # finished phases are not repeated
    assert s.phases["provision"].attempts == 2


async def test_failed_phase_status_line():
    ps = phases(verify=ScriptedPhase("verify", outcome="failed", message="hash\nmismatch"))
    s = await run_phases(ps, new_state(), FakeWizard())
    assert status_line(s) == "FAILED: verify: hash mismatch"


async def test_a_bug_propagates():
    with pytest.raises(RuntimeError):
        await run_phases(phases(scan=ScriptedPhase("scan", outcome="crash")), new_state(),
                         FakeWizard())


async def test_local_mode_skips_ssh():
    ssh = ScriptedPhase("ssh")
    s = await run_phases(phases(ssh=ssh), new_state(mode="local"), FakeWizard())
    assert ssh.runs == 0 and s.phases["ssh"].status == "skipped" and s.done


async def test_missing_phase_never_reports_done():
    ps = [p for p in phases() if p.id != "cleanup"]
    s = await run_phases(ps, new_state(), FakeWizard())
    assert status_line(s) == "FAILED: cleanup: phase not available"


async def test_running_line_and_detail():
    s = new_state().with_phase("preflight", status="done")
    assert status_line(s) == "RUNNING: wizard (2/13)"
    s = await step(ScriptedPhase("wizard", detail={"port": 8765}), s, FakeWizard())
    assert s.phases["wizard"].detail == {"port": 8765}


# ------------------------------------------------------------------ forms

def owner_form():
    return Form(id="owner.password", phase="owner", title="Owner password", fields=(
        FormField(name="password", kind="secret", label="Password"),
        FormField(name="kind", kind="choice", label="Kind", choices=(
            Choice(value="simple", label="Simple"),
            Choice(value="advanced", label="Advanced", disabled=True))),
        FormField(name="words", kind="retype_words", label="Words 2, 7, 11",
                  positions=(2, 7, 11)),
        FormField(name="stats", kind="confirm", label="Send anonymous statistics",
                  required=False),
        FormField(name="url", kind="info", label="Your server", default="https://x/mcp"),
    ))


def test_form_shapes():
    with pytest.raises(ValidationError):
        FormField(name="x", kind="choice", label="x")
    with pytest.raises(ValidationError):
        FormField(name="x", kind="secret", label="x", default="hunter2")
    with pytest.raises(ValidationError):
        FormField(name="Bad Name", kind="text", label="x")
    with pytest.raises(ValidationError):
        Form(id="f", phase="owner", title="t", fields=(
            FormField(name="a", kind="text", label="a"),
            FormField(name="a", kind="text", label="a")))


def test_validate_answers():
    f = owner_form()
    good = Answers(f.id, {"kind": "simple", "words": ("a", "b", "c")},
                   {"password": SecretStr("pw")})
    assert validate_answers(f, good) is good
    bad = [
        Answers(f.id, {"kind": "simple", "words": ("a", "b", "c"), "password": "pw"}),
        Answers(f.id, {"kind": "advanced", "words": ("a", "b", "c")},
                {"password": SecretStr("pw")}),
        Answers(f.id, {"kind": "simple", "words": ("a", "b")}, {"password": SecretStr("pw")}),
        Answers(f.id, {"kind": "simple", "words": ("a", "b", "c"), "url": "y"},
                {"password": SecretStr("pw")}),
        Answers(f.id, {"kind": "simple", "words": ("a", "b", "c"), "extra": "y"},
                {"password": SecretStr("pw")}),
        Answers("other", {}, {}),
        Answers(f.id, {"kind": "simple", "words": ("a", "b", "c")}, {"password": SecretStr("")}),
    ]
    for a in bad:
        with pytest.raises(AnswersInvalid):
            validate_answers(f, a)


def test_text_is_one_line():
    f = Form(id="t", phase="ssh", title="t", fields=(
        FormField(name="host", kind="text", label="Host"),))
    with pytest.raises(AnswersInvalid):
        validate_answers(f, Answers("t", {"host": "a\nb"}))


def test_answers_hide_secrets():
    a = Answers("f", {"x": "1"}, {"password": SecretStr("hunter2")})
    assert "hunter2" not in repr(a)
    assert a.secret("password") == "hunter2"


async def test_fake_wizard_scripts_and_records():
    f = owner_form()
    ui = FakeWizard(answers={f.id: [
        {"kind": "simple", "words": ("a", "b", "c"), "password": SecretStr("pw")}]})
    a = await ui.ask(f)
    assert a.secret("password") == "pw" and a.text("kind") == "simple"
    with pytest.raises(UnscriptedForm):
        await ui.ask(f)
    ui.progress("line")
    await ui.needs_user("do x")
    assert ui.lines == ["line"] and ui.needs == ["do x"]
