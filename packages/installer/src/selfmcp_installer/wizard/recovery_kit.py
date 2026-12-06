"""Phase 13 "recovery_kit" (ARCH §13.3): a PDF with what the owner needs when this
computer is gone: server address, recovery phrase, restic password, authenticator
recovery codes, the SSH key. Built in memory, offered once as a download from the local
wizard, never written to disk by the installer; DONE only after "I saved it".

The secrets live in ``KitMemory`` (this process only). After a daemon restart the kit
gets them back from the server after the owner's password: a new recovery phrase, the
restic password shown again, new authenticator recovery codes. When the server cannot
give one, the PDF says plainly that it is missing (never "no backup target").
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import SecretStr

from selfmcp_installer.contracts.phase import NeedsUser
from selfmcp_installer.contracts.state import InstallState
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import Choice, Form, FormField, WizardBridge
from selfmcp_installer.wizard.owner import (
    MAX_TRIES,
    RETYPE_COUNT,
    retype_form,
    rotate_phrase_with_password,
)
from selfmcp_installer.wizard.owner_api import OwnerSetupApi, OwnerSetupError

if TYPE_CHECKING:
    from selfmcp_installer.daemon import DownloadSink, KitMemory

FILENAME = "selfmcp-recovery-kit.pdf"


@dataclass(frozen=True)
class KitContent:
    server: str
    created: datetime
    install_id: str
    mode: str
    recovery_phrase: SecretStr
    restic_password: SecretStr | None = None
    totp_codes: tuple[SecretStr, ...] = ()
    ssh_user: str | None = None
    ssh_key: SecretStr | None = None
    backup: str | None = None
    totp_enrolled: bool = False
    ssh_password_off: bool = False  # recorded by provisioning, never assumed
    notes: tuple[str, ...] = field(default_factory=tuple)


def _latin(text: str) -> str:
    return text.encode("latin-1", "replace").decode("latin-1")


def build_kit_pdf(kit: KitContent, *, compress: bool = True) -> bytes:
    """The kit as PDF bytes (A4, core fonts; BIP-39 words and keys are ASCII)."""
    from fpdf import FPDF

    pdf = FPDF(format="A4")
    pdf.set_compression(compress)
    pdf.set_title("SelfMCP recovery kit")
    pdf.set_creator("selfmcp-install")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    width = pdf.w - pdf.l_margin - pdf.r_margin

    def head(text: str) -> None:
        pdf.ln(3)
        pdf.set_font("Helvetica", "B", 13)
        pdf.multi_cell(width, 7, _latin(text), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)

    def para(text: str) -> None:
        pdf.multi_cell(width, 5, _latin(text), new_x="LMARGIN", new_y="NEXT")

    def mono(text: str, size: int = 10) -> None:
        pdf.set_font("Courier", "", size)
        pdf.multi_cell(width, 4.5 if size < 10 else 5.5, _latin(text), new_x="LMARGIN",
                       new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)

    pdf.set_font("Helvetica", "B", 18)
    pdf.cell(width, 10, "SelfMCP recovery kit", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    para(f"Made {kit.created.strftime('%Y-%m-%d %H:%M UTC')}. Install {kit.install_id}. "
         f"Mode: {kit.mode}.")
    para("Anyone holding this page can open your vault. Print it or keep it in a password "
         "manager, not only on this computer. Do not send it to an AI app.")

    head("Your server")
    mono(kit.server)
    if kit.ssh_user:
        para(f"SSH user: {kit.ssh_user}. " + (
            "Password sign-in is switched off; use the key below." if kit.ssh_password_off
            else "Sign in with the key below."))

    head("Recovery phrase (24 words)")
    words = kit.recovery_phrase.get_secret_value().split()
    rows = [words[i:i + 4] for i in range(0, len(words), 4)]
    mono("\n".join("   ".join(f"{r * 4 + c + 1:>2}. {w:<10}" for c, w in enumerate(row))
                   for r, row in enumerate(rows)))
    para("Unlocks the vault if you forget your password. Restore: "
         "selfmcp-install restore, then choose \"recovery phrase\".")

    head("Backups")
    if kit.restic_password is not None:
        para(f"Target: {kit.backup or 'set in the panel'}. Backup encryption password "
             "(restic):")
        mono(kit.restic_password.get_secret_value())
    elif kit.backup in (None, "none"):
        para("No backup target was set. Add one in the panel (Advanced) and print a new "
             "kit.")
    else:
        para(f"Backup target {kit.backup} is set, but its encryption password (restic) is "
             "NOT in this kit. Print a new kit from the panel (Advanced) to have it; "
             "without it the backups cannot be restored when the server is gone.")

    if kit.totp_codes:
        head("Authenticator recovery codes")
        para("Each code signs you in once if you lose the authenticator app.")
        mono("   ".join(c.get_secret_value() for c in kit.totp_codes))
    elif kit.totp_enrolled:
        head("Authenticator recovery codes")
        para("Not in this kit. Make new codes in the panel (Security) and print a new kit.")

    if kit.ssh_key is not None:
        head("SSH key for the server")
        para("Save this as a file (for example selfmcp_ed25519), make it private to you, and "
             "connect with: ssh -i selfmcp_ed25519 " + (kit.ssh_user or "selfmcp") + "@"
             + kit.server.split("//")[-1].split("/")[0])
        mono(kit.ssh_key.get_secret_value(), size=7)

    for n in kit.notes:
        para(n)
    out = pdf.output()
    return bytes(out)


class RecoveryKitPhase:
    id: PhaseId = "recovery_kit"

    def __init__(self, api: Callable[[InstallState], OwnerSetupApi], kit: KitMemory,
                 downloads: Callable[[], DownloadSink | None], *,
                 ssh_key_path: Callable[[], Path | None] = lambda: None,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._api, self.kit, self._downloads = api, kit, downloads
        self._ssh_key_path, self._now = ssh_key_path, now

    def check(self, state: InstallState) -> bool:
        return False  # only the owner's "saved" tick completes this phase

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        sink = self._downloads()
        if sink is None:
            raise NeedsUser("the installer window is not running; run: selfmcp-install "
                            "resume")
        password: SecretStr | None = None
        if self.kit.recovery_phrase is None:
            password = await self._new_phrase(state, ui)
        assert self.kit.recovery_phrase is not None
        await self._refill(state, ui, password)
        content = self.content(state)
        link = sink.offer(FILENAME, build_kit_pdf(content), "application/pdf")
        try:
            await ui.ask(save_form(link))
        finally:
            withdraw = getattr(sink, "withdraw", None)
            if withdraw is not None:
                withdraw(link)
        self.kit.clear()
        ui.progress("recovery kit saved")
        return state

    def _missing(self, state: InstallState) -> tuple[bool, bool]:
        restic = state.owner.backup not in (None, "none") and self.kit.restic_password is None
        codes = state.owner.totp and not self.kit.totp_recovery_codes
        return restic, codes

    async def _refill(self, state: InstallState, ui: WizardBridge,
                      password: SecretStr | None) -> None:
        """Get the restic password and new TOTP recovery codes back from the server when
        this process lost them. ``password`` is set when the owner just typed it for a
        new phrase (then it is not asked again)."""
        need_restic, need_codes = self._missing(state)
        if not (need_restic or need_codes):
            return
        api = self._api(state)
        error: str | None = None
        for _ in range(MAX_TRIES):
            proven = password is not None
            given = password
            if given is None:
                a = await ui.ask(refill_form(need_restic, need_codes, error))
                if a.picked("next")[0] == "skip":
                    return
                given = a.secrets.get("password")
                if given is None or not given.get_secret_value():
                    error = "Type your owner password, or choose to make the kit without them."
                    continue
            try:
                if need_restic:
                    self.kit.restic_password = await api.backup_password(given)
                    need_restic = False
                if need_codes:
                    self.kit.totp_recovery_codes = await api.new_totp_codes(given)
                    need_codes = False
                return
            except OwnerSetupError as e:
                if proven:  # the password is right; the server cannot give it: say so
                    ui.progress(f"recovery kit: not everything could be fetched ({e})")
                    return
                error = str(e)

    async def _new_phrase(self, state: InstallState, ui: WizardBridge) -> SecretStr | None:
        import secrets

        # The phrase lived only in the process that showed it; after a restart the owner
        # still has it on paper, and a server that cannot rotate it left no way on
        # (2026-12-06). Typing the written-down words comes first.
        error: str | None = None
        for _ in range(MAX_TRIES):
            a = await ui.ask(phrase_source_form(error))
            if a.picked("next")[0] != "typed":
                break
            typed = a.secrets.get("phrase")
            words = (typed.get_secret_value() if typed else "").lower().split()
            words = [w for w in words if not w.rstrip(".").isdigit()]  # "1. about 2. ..."
            if len(words) == 24 and all(w.isalpha() for w in words):
                self.kit.recovery_phrase = SecretStr(" ".join(words))
                return None
            error = "Type all 24 words in order, separated by spaces."
        api = self._api(state)
        try:
            phrase, password = await rotate_phrase_with_password(api, ui, "recovery_kit")
        except OwnerSetupError as e:
            raise NeedsUser(f"your server refused: {e}") from None
        words = phrase.split()
        rng = secrets.SystemRandom()
        for _ in range(MAX_TRIES):
            await ui.ask(Form(id="recovery_kit.phrase", phase="recovery_kit",
                              title="Your new recovery phrase",
                              intro="Write these 24 words down. The old phrase no longer "
                                    "works.",
                              fields=(FormField(name="phrase", kind="info",
                                                label="Recovery phrase", default="  ".join(
                                                    f"{i}. {w}" for i, w in
                                                    enumerate(words, 1))),
                                      FormField(name="written", kind="confirm",
                                                label="I wrote the 24 words down"))))
            positions = tuple(sorted(rng.sample(range(1, len(words) + 1), RETYPE_COUNT)))
            a = await ui.ask(retype_form(positions).model_copy(
                update={"id": "recovery_kit.recovery_check", "phase": "recovery_kit"}))
            if all(t.strip().lower() == words[p - 1].lower()
                   for t, p in zip(a.picked("words"), positions, strict=True)):
                self.kit.recovery_phrase = phrase.words
                return password
        raise NeedsUser("the new recovery phrase was not confirmed; open the installer "
                        "window and try again")

    def content(self, state: InstallState) -> KitContent:
        t = state.target
        server = t.canonical_url or (f"https://{t.host}/mcp" if t.host else
                                     f"http://127.0.0.1:{t.local_port}/mcp")
        key: SecretStr | None = None
        path = self._ssh_key_path() if t.mode == "cloud" else None
        if path is not None and path.is_file():
            key = SecretStr(path.read_text("utf-8"))
        assert self.kit.recovery_phrase is not None
        return KitContent(
            server=server, created=self._now(), install_id=str(state.install_id),
            mode=t.mode, recovery_phrase=self.kit.recovery_phrase,
            restic_password=self.kit.restic_password, totp_codes=self.kit.totp_recovery_codes,
            ssh_user=t.admin_user if t.mode == "cloud" else None, ssh_key=key,
            backup=state.owner.backup, totp_enrolled=state.owner.totp,
            ssh_password_off=t.mode == "cloud" and any(
                state.phases[p].detail.get("password_auth_disabled") is True
                for p in ("ssh", "provision")))


def refill_form(restic: bool, codes: bool, error: str | None = None) -> Form:
    missing = " and ".join(x for x in (
        "the backup encryption password" if restic else "",
        "new authenticator recovery codes (the old ones stop working)" if codes else "")
        if x)
    intro = ("The installer was restarted, so some secrets for the kit are no longer on "
             f"this computer. Type your owner password to put {missing} into the kit.")
    return Form(
        id="recovery_kit.refill", phase="recovery_kit", title="Complete your recovery kit",
        intro=f"{error}\n\n{intro}" if error else intro,
        fields=(
            FormField(name="password", kind="secret", label="Owner password",
                      required=False),
            FormField(name="next", kind="choice", label="What to do", default="fetch",
                      choices=(Choice(value="fetch", label="Add them to the kit"),
                               Choice(value="skip", label="Make the kit without them",
                                      hint="the kit then says what is missing; print a "
                                           "new kit from the panel later"))),
        ), submit="Continue")


def save_form(link: str) -> Form:
    return Form(
        id="recovery_kit.save", phase="recovery_kit", title="Save your recovery kit",
        intro="Download the kit and print it or store it in a password manager. Anyone "
              "who has it can open your vault, so do not keep it only on this computer and "
              "do not send it to an AI app.",
        fields=(
            FormField(name="download", kind="info", label="Recovery kit (PDF)",
                      default=link, help="The link works only in this window."),
            FormField(name="saved", kind="confirm",
                      label="I saved the recovery kit somewhere safe"),
        ), submit="Finish")


def kit_texts(content: KitContent) -> Sequence[str]:
    """Plain strings that must appear in the kit (for tests)."""
    return (content.server, *content.recovery_phrase.get_secret_value().split())


def phrase_source_form(error: str | None = None) -> Form:
    return Form(
        id="recovery_kit.phrase_source", phase="recovery_kit",
        title="Your recovery phrase for the kit",
        intro=((error + "\n\n") if error else "") + (
            "The installer was restarted, so the recovery phrase it showed before is no "
            "longer on this computer. Type the 24 words you wrote down, or make a new "
            "phrase with your owner password (the old one then stops working)."),
        fields=(FormField(name="next", kind="choice", label="Recovery phrase",
                          default="typed", choices=(
                              Choice(value="typed", label="Type the phrase I wrote down"),
                              Choice(value="new", label="Make a new phrase"))),
                FormField(name="phrase", kind="secret", label="The 24 words",
                          required=False)))
