"""Phase 5 "owner": password + vault, recovery phrase re-typed, passkeys, TOTP, statistics
disclosure, backup target or the explicit "no backups" tick; resumable from the server."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr
from wizard_fakes import (
    GOOD_CODE,
    GOOD_PASSWORD,
    WORDS,
    FakeOwnerApi,
    PhraseMemory,
    owner_script,
)

from selfmcp_installer.contracts import Answers, Form
from selfmcp_installer.contracts.phase import NeedsUser, step
from selfmcp_installer.contracts.state import dump_state
from selfmcp_installer.daemon import KitMemory
from selfmcp_installer.testing import FakeWizard, new_state
from selfmcp_installer.wizard import statistics
from selfmcp_installer.wizard.owner import OwnerPhase

pytestmark = pytest.mark.m5


def phase(api: FakeOwnerApi, kit: KitMemory | None = None) -> OwnerPhase:
    return OwnerPhase(lambda s: api, kit or KitMemory())


async def test_happy_path_cloud() -> None:
    api = FakeOwnerApi()
    kit = KitMemory()
    wiz = FakeWizard(answers=owner_script(api=api))
    s = await step(phase(api, kit), new_state(), wiz)
    assert s.phases["owner"].status == "done"
    o = s.owner
    assert (o.password_set, o.password_kind, o.passkeys, o.totp, o.recovery_retyped,
            o.statistics, o.backup) == (True, "simple", 2, True, True, True, "s3")
    assert [f.id for f in wiz.asked] == [
        "owner.password", "owner.recovery", "owner.recovery_check", "owner.passkeys",
        "owner.totp", "owner.statistics", "owner.backup", "owner.backup_s3"]
    assert api.password == GOOD_PASSWORD
    assert kit.recovery_phrase is not None and kit.restic_password is not None
    assert len(kit.totp_recovery_codes) == 3
    # nothing secret reaches the state file
    raw = dump_state(s).decode()
    assert GOOD_PASSWORD not in raw and kit.restic_password.get_secret_value() not in raw
    assert not any(w in raw for w in WORDS[:5])
    assert phase(api).check(s)


async def test_advanced_mode_needs_a_different_vault_password() -> None:
    api = FakeOwnerApi()
    script = owner_script(kind="advanced", api=api)
    same = dict(script["owner.password"])
    same["vault_password"] = same["vault_password_repeat"] = SecretStr(GOOD_PASSWORD)
    script["owner.password"] = [same, script["owner.password"]]
    wiz = FakeWizard(answers=script)
    s = await step(phase(api), new_state(), wiz)
    assert s.owner.password_kind == "advanced" and api.password_kind == "advanced"
    second = [f for f in wiz.asked if f.id == "owner.password"][1]
    assert second.intro is not None and "must differ" in second.intro


@pytest.mark.parametrize(("pw", "repeat", "msg"), [
    ("short", "short", "at least 12"),
    (GOOD_PASSWORD, GOOD_PASSWORD + "x", "not the same")])
async def test_password_rules_reask(pw: str, repeat: str, msg: str) -> None:
    api = FakeOwnerApi()
    script = owner_script(api=api)
    script["owner.password"] = [{"password_kind": "simple", "password": SecretStr(pw),
                                 "password_repeat": SecretStr(repeat)},
                                script["owner.password"]]
    wiz = FakeWizard(answers=script)
    await step(phase(api), new_state(), wiz)
    again = [f for f in wiz.asked if f.id == "owner.password"][1]
    assert again.intro is not None and msg in again.intro
    assert api.calls.count("create_owner") == 1


async def test_wrong_retype_shows_phrase_again() -> None:
    api = FakeOwnerApi()
    mem = PhraseMemory(wrong_first=1)
    wiz = FakeWizard(answers=owner_script(api=api, memory=mem))
    s = await step(phase(api), new_state(), wiz)
    assert s.owner.recovery_retyped
    shown = [f for f in wiz.asked if f.id == "owner.recovery"]
    assert len(shown) == 2 and shown[1].intro and "did not match" in shown[1].intro
    checks = [f for f in wiz.asked if f.id == "owner.recovery_check"]
    assert all(len(f.field("words").positions) == 3 for f in checks)


async def test_resume_after_restart_rotates_the_lost_phrase() -> None:
    api = FakeOwnerApi(owner_exists=True, password_kind="simple", password=GOOD_PASSWORD)
    kit = KitMemory()
    script = owner_script(api=api)
    script["owner.recovery_rotate"] = {"password": SecretStr(GOOD_PASSWORD)}
    wiz = FakeWizard(answers=script)
    s = await step(phase(api, kit), new_state(), wiz)
    assert s.owner.recovery_retyped and "rotate_recovery" in api.calls
    assert "create_owner" not in api.calls
    assert kit.recovery_phrase is not None
    assert kit.recovery_phrase.get_secret_value().split()[0] == WORDS[-1]


async def test_resume_skips_what_the_server_has() -> None:
    api = FakeOwnerApi(owner_exists=True, password_kind="simple", passkeys=1, totp=True)
    st = new_state()
    st = st.touch(owner=st.owner.model_copy(update={
        "password_set": True, "recovery_retyped": True, "statistics": False,
        "backup": "none"}))
    wiz = FakeWizard(answers={"owner.passkeys": {"next": "done"}})
    s = await step(phase(api), st, wiz)
    assert s.phases["owner"].status == "done"
    assert [f.id for f in wiz.asked] == ["owner.passkeys"]
    assert s.owner.statistics is False and s.owner.backup == "none"


async def test_passkey_done_without_any_reasks_and_skip_is_allowed() -> None:
    api = FakeOwnerApi()
    script = owner_script(api=api)
    script["owner.passkeys"] = [{"next": "done"}, {"next": "skip"}]
    wiz = FakeWizard(answers=script)
    s = await step(phase(api), new_state(), wiz)
    asked = [f for f in wiz.asked if f.id == "owner.passkeys"]
    assert len(asked) == 2 and asked[1].intro and "No passkey has reached" in asked[1].intro
    assert s.owner.passkeys == 0
    links = [f.field("laptop_link").default for f in asked]
    assert all(str(x).startswith("https://hub.example.test/setup/passkey") for x in links)


async def test_totp_wrong_code_then_right() -> None:
    api = FakeOwnerApi()
    script = owner_script(api=api)
    script["owner.totp"] = [{"code": "000000"}, {"code": GOOD_CODE}]
    wiz = FakeWizard(answers=script)
    s = await step(phase(api), new_state(), wiz)
    assert s.owner.totp and api.calls.count("totp_confirm") == 2
    totp = [f for f in wiz.asked if f.id == "owner.totp"]
    assert totp[0].field("setup_link").default.startswith("otpauth://")  # type: ignore[union-attr]


async def test_statistics_disclosed_before_choice_default_on() -> None:
    api = FakeOwnerApi()
    wiz = FakeWizard(answers=owner_script(api=api, statistics="off"))
    s = await step(phase(api), new_state(), wiz)
    form = next(f for f in wiz.asked if f.id == "owner.statistics")
    assert form.intro == statistics.DISCLOSURE
    assert "Nothing has been sent" in statistics.DISCLOSURE
    assert form.field("statistics").default == "on"  # REQ: on by default, opt-out
    assert s.owner.statistics is False and api.statistics is False
    # the choice reaches the server before any later step
    assert api.calls.index("set_statistics") < api.calls.index("set_backup")


async def test_no_backups_needs_the_explicit_tick() -> None:
    api = FakeOwnerApi()
    script = owner_script(api=api, backup="none")

    def untick(form: Form) -> Answers:
        return Answers(form.id, {"no_backups": False})

    script["owner.backup_none"] = untick
    with pytest.raises(Exception, match="must be ticked"):
        await step(phase(api), new_state(), FakeWizard(answers=script))
    api2 = FakeOwnerApi()
    ok = await step(phase(api2), new_state(),
                    FakeWizard(answers=owner_script(api=api2, backup="none")))
    assert ok.owner.backup == "none"


async def test_backup_refused_shows_server_reason() -> None:
    api = FakeOwnerApi(refuse_backup=["bucket not found"])
    script = owner_script(api=api)
    script["owner.backup"] = [{"target": "s3"}, {"target": "s3"}]
    script["owner.backup_s3"] = [script["owner.backup_s3"], script["owner.backup_s3"]]
    wiz = FakeWizard(answers=script)
    s = await step(phase(api), new_state(), wiz)
    assert s.owner.backup == "s3"
    again = [f for f in wiz.asked if f.id == "owner.backup"][1]
    assert again.intro and "bucket not found" in again.intro
    assert api.backup_settings["bucket"] == "notes-backup"


async def test_server_refusal_is_needs_user() -> None:
    api = FakeOwnerApi(fail_all="setup token expired")
    s = await step(phase(api), new_state(), FakeWizard())
    assert s.phases["owner"].status == "needs_user"
    assert "setup token expired" in (s.phases["owner"].message or "")


async def test_check_is_false_until_everything_is_chosen() -> None:
    p = phase(FakeOwnerApi())
    st = new_state()
    assert not p.check(st)
    part: Any = st.owner.model_copy(update={"password_set": True, "totp": True,
                                            "recovery_retyped": True, "statistics": True})
    assert not p.check(st.touch(owner=part))


async def test_too_many_wrong_passwords_is_needs_user() -> None:
    api = FakeOwnerApi()
    bad = {"password_kind": "simple", "password": SecretStr("x"), "password_repeat":
           SecretStr("x")}
    s = await step(phase(api), new_state(), FakeWizard(answers={"owner.password": [
        dict(bad) for _ in range(8)]}))
    assert s.phases["owner"].status == "needs_user"
    with pytest.raises(NeedsUser):
        await phase(api).run(new_state(), FakeWizard(answers={"owner.password": [
            dict(bad) for _ in range(8)]}))


async def test_passkey_link_error_still_offers_skip() -> None:
    """A server that cannot give a link must not trap the owner before TOTP."""
    api = FakeOwnerApi(link_error="passkeys need a host name")
    script = owner_script(api=api)
    script["owner.passkeys"] = {"next": "skip"}
    wiz = FakeWizard(answers=script)
    s = await step(phase(api), new_state(), wiz)
    assert s.phases["owner"].status == "done" and s.owner.totp
    form = next(f for f in wiz.asked if f.id == "owner.passkeys")
    assert form.intro and "could not give a passkey link" in form.intro
    # honest when there is no link (the server answered 409): no dead links shown,
    # "Continue without a passkey" is preselected and "I added" cannot be picked
    assert "cannot add passkeys right now" in form.intro
    assert not any(f.name.endswith("_link") for f in form.fields)
    nxt = form.field("next")
    assert nxt.default == "skip"
    assert next(c for c in nxt.choices if c.value == "done").disabled


async def test_passkey_screen_never_preselects_i_added_my_passkeys() -> None:
    from selfmcp_installer.wizard.owner import passkey_form

    form = passkey_form("https://hub.example.test/setup/passkey?device=laptop",
                        "https://hub.example.test/setup/passkey?device=phone", 0)
    nxt = form.field("next")
    assert nxt.default is None and not any(c.disabled for c in nxt.choices)
    assert form.field("laptop_link").default.startswith("https://")


async def test_passkeys_never_added_and_never_skipped_is_needs_user() -> None:
    api = FakeOwnerApi()
    script = owner_script(api=api)
    script["owner.passkeys"] = {"next": "done"}  # says done, but nothing reaches the server
    s = await step(phase(api), new_state(), FakeWizard(answers=script))
    assert s.phases["owner"].status == "needs_user"
    assert "Continue without a passkey" in (s.phases["owner"].message or "")
    assert "totp_begin" not in api.calls


async def test_checkpoint_keeps_the_confirmed_phrase_when_totp_fails() -> None:
    api = FakeOwnerApi()
    saved: list[Any] = []
    p = OwnerPhase(lambda s: api, KitMemory(), checkpoint=saved.append)
    script = owner_script(api=api)
    script["owner.totp"] = {"code": "000000"}
    s = await step(p, new_state(), FakeWizard(answers=script))
    assert s.phases["owner"].status == "needs_user"
    assert saved and saved[-1].owner.recovery_retyped and saved[-1].owner.passkeys == 2
    assert not s.owner.recovery_retyped  # ``step`` alone returns the state before the run
