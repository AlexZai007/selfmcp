"""Phase 13 "recovery_kit": PDF in memory, offered once, DONE only after "saved"; a lost
phrase (daemon restart) is replaced after the owner's password."""

from __future__ import annotations

import zlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr
from wizard_fakes import GOOD_PASSWORD, WORDS, WORDS2, FakeOwnerApi, PhraseMemory, fake_secret

from selfmcp_installer.contracts.phase import step
from selfmcp_installer.daemon import KitMemory
from selfmcp_installer.testing import FakeWizard, new_state
from selfmcp_installer.wizard.recovery_kit import (
    KitContent,
    RecoveryKitPhase,
    build_kit_pdf,
)

pytestmark = pytest.mark.m5


class Sink:
    def __init__(self) -> None:
        self.offered: dict[str, bytes] = {}
        self.withdrawn: list[str] = []

    def offer(self, filename: str, data: bytes, media_type: str) -> str:
        assert media_type == "application/pdf" and filename.endswith(".pdf")
        link = f"/download/k{len(self.offered)}"
        self.offered[link] = data
        return link

    def withdraw(self, link: str) -> None:
        self.withdrawn.append(link)


def pdf_text(data: bytes) -> str:
    """Concatenate the (possibly deflated) content streams of a small fpdf2 file."""
    out = []
    for chunk in data.split(b"stream")[1:]:
        body = chunk.split(b"endstream")[0].strip(b"\r\n")
        try:
            out.append(zlib.decompress(body).decode("latin-1"))
        except zlib.error:
            out.append(body.decode("latin-1"))
    return "\n".join(out)


def test_pdf_has_server_phrase_restic_and_key() -> None:
    restic = fake_secret("p", 32)
    key = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nAAAA\n-----END OPENSSH " + \
        "PRIVATE KEY-----"
    data = build_kit_pdf(KitContent(
        server="https://hub.example.test/mcp", created=datetime(2026, 12, 4, tzinfo=UTC),
        install_id="i-1", mode="cloud", recovery_phrase=SecretStr(" ".join(WORDS)),
        restic_password=SecretStr(restic), totp_codes=(SecretStr("c0de1"),),
        ssh_user="selfmcp", ssh_key=SecretStr(key), backup="s3"))
    assert data.startswith(b"%PDF")
    text = pdf_text(data)
    for needle in ("https://hub.example.test/mcp", WORDS[0], WORDS[-1], restic, "c0de1",
                   "AAAA", "selfmcp@hub.example.test"):
        assert needle in text, needle


async def test_phase_offers_then_needs_the_saved_tick(tmp_path: Path) -> None:
    kit = KitMemory(recovery_phrase=SecretStr(" ".join(WORDS)),
                    restic_password=SecretStr(fake_secret("p", 32)))
    key = tmp_path / "selfmcp_ed25519"
    key.write_text("KEYDATA")
    sink = Sink()
    p = RecoveryKitPhase(lambda s: FakeOwnerApi(), kit, lambda: sink,
                         ssh_key_path=lambda: key)
    wiz = FakeWizard(answers={"recovery_kit.save": {"saved": True}})
    st = await step(p, new_state(), wiz)
    assert st.phases["recovery_kit"].status == "done"
    (link, data), = sink.offered.items()
    assert wiz.asked[0].field("download").default == link
    assert sink.withdrawn == [link]
    assert "KEYDATA" in pdf_text(data)
    assert kit.recovery_phrase is None and kit.restic_password is None  # forgotten


async def test_without_tick_the_phase_is_not_done() -> None:
    kit = KitMemory(recovery_phrase=SecretStr(" ".join(WORDS)))
    sink = Sink()
    p = RecoveryKitPhase(lambda s: FakeOwnerApi(), kit, lambda: sink)
    wiz = FakeWizard(answers={"recovery_kit.save": {"saved": False}})
    with pytest.raises(Exception, match="must be ticked"):
        await step(p, new_state(), wiz)
    assert kit.recovery_phrase is not None and sink.withdrawn  # nothing lost, link gone
    assert not p.check(new_state())


async def test_lost_phrase_is_rotated_after_password() -> None:
    api = FakeOwnerApi(owner_exists=True, password=GOOD_PASSWORD)
    kit = KitMemory()
    mem = PhraseMemory()
    sink = Sink()
    p = RecoveryKitPhase(lambda s: api, kit, lambda: sink)
    wiz = FakeWizard(answers={
        "recovery_kit.phrase_source": {"next": "new"},
        "recovery_kit.recovery_rotate": [{"password": SecretStr("wrong-password-x")},
                                         {"password": SecretStr(GOOD_PASSWORD)}],
        "recovery_kit.phrase": mem.shown, "recovery_kit.recovery_check": mem.retype,
        "recovery_kit.save": {"saved": True}})
    st = await step(p, new_state(), wiz)
    assert st.phases["recovery_kit"].status == "done"
    assert mem.words == list(WORDS2)
    assert WORDS2[0] in pdf_text(next(iter(sink.offered.values())))
    rotate = [f for f in wiz.asked if f.id == "recovery_kit.recovery_rotate"]
    assert rotate[1].intro and "wrong password" in rotate[1].intro


async def test_local_mode_kit_has_local_url_and_no_ssh_key(tmp_path: Path) -> None:
    key = tmp_path / "k"
    key.write_text("KEYDATA")
    kit = KitMemory(recovery_phrase=SecretStr(" ".join(WORDS)))
    p = RecoveryKitPhase(lambda s: FakeOwnerApi(), kit, lambda: Sink(),
                         ssh_key_path=lambda: key)
    c = p.content(new_state(mode="local"))
    assert c.server == "http://127.0.0.1:8765/mcp" and c.ssh_key is None


async def test_no_wizard_window_is_needs_user() -> None:
    p = RecoveryKitPhase(lambda s: FakeOwnerApi(), KitMemory(), lambda: None)
    st = await step(p, new_state(), FakeWizard())
    assert st.phases["recovery_kit"].status == "needs_user"


def restarted_state(backup: str = "s3", totp: bool = True):  # type: ignore[no-untyped-def]
    st = new_state()
    return st.touch(owner=st.owner.model_copy(update={
        "password_set": True, "recovery_retyped": True, "totp": totp,
        "statistics": True, "backup": backup}))


async def test_restart_refills_restic_and_codes_with_the_rotation_password() -> None:
    """After a restart the kit gets the phrase, restic password and TOTP codes back; the
    owner types the password once."""
    api = FakeOwnerApi(owner_exists=True, password=GOOD_PASSWORD, restic=fake_secret("q", 32))
    kit, mem, sink = KitMemory(), PhraseMemory(), Sink()
    p = RecoveryKitPhase(lambda s: api, kit, lambda: sink)
    wiz = FakeWizard(answers={
        "recovery_kit.phrase_source": {"next": "new"},
        "recovery_kit.recovery_rotate": {"password": SecretStr(GOOD_PASSWORD)},
        "recovery_kit.phrase": mem.shown, "recovery_kit.recovery_check": mem.retype,
        "recovery_kit.save": {"saved": True}})
    st = await step(p, restarted_state(), wiz)
    assert st.phases["recovery_kit"].status == "done"
    assert "recovery_kit.refill" not in [f.id for f in wiz.asked]
    text = pdf_text(next(iter(sink.offered.values())))
    assert api.restic and api.restic in text
    assert "No backup target" not in text and "NOT in this kit" not in text
    assert "Authenticator recovery codes" in text and "Not in this kit" not in text
    assert {"backup_password", "new_totp_codes"} <= set(api.calls)


async def test_missing_restic_only_asks_the_password_and_retries() -> None:
    api = FakeOwnerApi(owner_exists=True, password=GOOD_PASSWORD, restic=fake_secret("q", 32))
    kit = KitMemory(recovery_phrase=SecretStr(" ".join(WORDS)))
    sink = Sink()
    p = RecoveryKitPhase(lambda s: api, kit, lambda: sink)
    wiz = FakeWizard(answers={
        "recovery_kit.refill": [{"password": SecretStr("wrong-password-x"), "next": "fetch"},
                                {"password": SecretStr(GOOD_PASSWORD), "next": "fetch"}],
        "recovery_kit.save": {"saved": True}})
    st = await step(p, restarted_state(totp=False), wiz)
    assert st.phases["recovery_kit"].status == "done"
    refill = [f for f in wiz.asked if f.id == "recovery_kit.refill"]
    assert len(refill) == 2 and refill[1].intro and "wrong password" in refill[1].intro
    assert api.restic and api.restic in pdf_text(next(iter(sink.offered.values())))
    assert "rotate_recovery" not in api.calls


async def test_server_without_refill_says_what_is_missing_not_no_backup() -> None:
    api = FakeOwnerApi(owner_exists=True, password=GOOD_PASSWORD, no_kit_endpoints=True)
    kit, mem, sink = KitMemory(), PhraseMemory(), Sink()
    p = RecoveryKitPhase(lambda s: api, kit, lambda: sink)
    wiz = FakeWizard(answers={
        "recovery_kit.phrase_source": {"next": "new"},
        "recovery_kit.recovery_rotate": {"password": SecretStr(GOOD_PASSWORD)},
        "recovery_kit.phrase": mem.shown, "recovery_kit.recovery_check": mem.retype,
        "recovery_kit.save": {"saved": True}})
    st = await step(p, restarted_state(backup="b2"), wiz)
    assert st.phases["recovery_kit"].status == "done"
    text = pdf_text(next(iter(sink.offered.values())))
    assert "No backup target was set" not in text
    assert "Backup target b2 is set" in text and "NOT in this kit" in text
    assert "Not in this kit. Make new codes" in text


async def test_owner_may_make_the_kit_without_the_refill() -> None:
    api = FakeOwnerApi(owner_exists=True, password=GOOD_PASSWORD, restic=fake_secret("q", 32))
    kit = KitMemory(recovery_phrase=SecretStr(" ".join(WORDS)))
    sink = Sink()
    p = RecoveryKitPhase(lambda s: api, kit, lambda: sink)
    wiz = FakeWizard(answers={"recovery_kit.refill": {"next": "skip"},
                              "recovery_kit.save": {"saved": True}})
    st = await step(p, restarted_state(), wiz)
    assert st.phases["recovery_kit"].status == "done"
    assert "NOT in this kit" in pdf_text(next(iter(sink.offered.values())))


def test_cloud_kit_claims_password_ssh_off_only_when_recorded() -> None:
    kit = KitMemory(recovery_phrase=SecretStr(" ".join(WORDS)))
    p = RecoveryKitPhase(lambda s: FakeOwnerApi(), kit, lambda: Sink())
    st = new_state()
    assert not p.content(st).ssh_password_off
    st = st.with_phase("provision", detail={"password_auth_disabled": True})
    assert p.content(st).ssh_password_off


async def test_restart_takes_the_phrase_the_owner_wrote_down() -> None:
    # a server that cannot rotate the phrase left the kit with no way on (2026-12-06)
    api = FakeOwnerApi(owner_exists=True, password=GOOD_PASSWORD)
    kit = KitMemory()
    sink = Sink()
    p = RecoveryKitPhase(lambda s: api, kit, lambda: sink)
    numbered = " ".join(f"{i}. {w}" for i, w in enumerate(WORDS, 1))
    wiz = FakeWizard(answers={
        "recovery_kit.phrase_source": [{"next": "typed", "phrase": SecretStr("too few")},
                                       {"next": "typed", "phrase": SecretStr(numbered)}],
        "recovery_kit.save": {"saved": True}})
    st = await step(p, new_state(), wiz)
    assert st.phases["recovery_kit"].status == "done"
    assert WORDS[0] in pdf_text(next(iter(sink.offered.values())))
    assert not [f for f in wiz.asked if f.id == "recovery_kit.recovery_rotate"]
