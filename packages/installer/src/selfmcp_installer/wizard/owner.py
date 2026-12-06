"""Phase 5 "owner" (ARCH §13.3, §5.4): password (simple or advanced) and the vault,
recovery phrase (re-type 3 words), passkeys (laptop + phone), TOTP, statistics choice,
backup target or the explicit "no backups" tick (O27).

Every sub-step asks the server first (``OwnerSetupApi.status``), so a resumed phase skips
what the server already has (O14). Secrets stay in memory: the recovery phrase and the
restic password go to ``KitMemory`` for the recovery kit (phase 13), never to the state.
"""

from __future__ import annotations

import secrets as pysecrets
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from pydantic import SecretStr

from selfmcp_installer.contracts.phase import NeedsUser, PhaseFailed
from selfmcp_installer.contracts.state import InstallState, OwnerChoices
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import Answers, Choice, Form, FormField, WizardBridge
from selfmcp_installer.wizard import statistics
from selfmcp_installer.wizard.owner_api import (
    BackupTarget,
    OwnerSetupApi,
    OwnerSetupError,
    OwnerStatus,
    RecoveryPhrase,
)

if TYPE_CHECKING:
    from selfmcp_installer.daemon import KitMemory

MIN_PASSWORD = 12
MAX_TRIES = 8
RETYPE_COUNT = 3

BACKUP_FIELDS: dict[str, tuple[tuple[str, str, bool], ...]] = {
    # name, label, secret
    "s3": (("endpoint", "Endpoint URL (leave empty for AWS)", False),
           ("bucket", "Bucket", False), ("access_key_id", "Access key ID", False),
           ("secret_access_key", "Secret access key", True)),
    "b2": (("bucket", "Bucket", False), ("key_id", "Application key ID", False),
           ("application_key", "Application key", True)),
    "r2": (("account_id", "Account ID", False), ("bucket", "Bucket", False),
           ("access_key_id", "Access key ID", False),
           ("secret_access_key", "Secret access key", True)),
    "sftp": (("host", "Host", False), ("user", "User", False),
             ("path", "Folder on that host", False),
             ("password", "Password (leave empty to use an SSH key)", True)),
}
OPTIONAL_BACKUP = frozenset({("s3", "endpoint"), ("sftp", "password")})


def _err(prefix: str | None, text: str) -> str:
    return f"{prefix}\n\n{text}" if prefix else text


class OwnerPhase:
    id: PhaseId = "owner"

    def __init__(self, api: Callable[[InstallState], OwnerSetupApi], kit: KitMemory,
                 *, rng: pysecrets.SystemRandom | None = None,
                 checkpoint: Callable[[InstallState], None] | None = None) -> None:
        self._api = api
        self.kit = kit
        self.rng = rng or pysecrets.SystemRandom()
        # Saves progress inside the phase (the daemon keeps it when a later sub-step
        # stops the phase), so a retry does not ask for a confirmed phrase again.
        self._checkpoint = checkpoint or (lambda s: None)

    def check(self, state: InstallState) -> bool:
        o = state.owner
        return (o.password_set and o.totp and o.recovery_retyped
                and o.statistics is not None and o.backup is not None)

    async def run(self, state: InstallState, ui: WizardBridge) -> InstallState:
        api = self._api(state)
        try:
            st = await api.status()
            kind: str | None = st.password_kind
            if not st.owner_exists:
                kind, phrase = await self._password(api, ui)
                await self._show_and_retype(phrase, ui)
            elif not state.owner.recovery_retyped:
                # created before a restart: the phrase was shown once and is gone
                phrase = await rotate_phrase(api, ui, "owner")
                await self._show_and_retype(phrase, ui)
            choices = OwnerChoices(password_set=True,
                                   password_kind="advanced" if kind == "advanced" else "simple",
                                   recovery_retyped=True,
                                   **_keep(state.owner, "statistics", "backup"))
            state = self._save(state.touch(owner=choices))
            passkeys = await self._passkeys(api, ui, st)
            state = self._save(_owner(state, passkeys=passkeys))
            totp = st.totp or await self._totp(api, ui)
            state = self._save(_owner(state, totp=totp))
            # a choice the server already holds is kept: the server takes each choice
            # once (ADR 0072); the restic password then comes back in the recovery kit
            # phase, after the owner password
            stats = await self._statistics(api, ui, _first(state.owner.statistics,
                                                           st.statistics))
            state = self._save(_owner(state, statistics=stats))
            backup = await self._backup(api, ui, _first(state.owner.backup, st.backup))
        except OwnerSetupError as e:
            raise NeedsUser(f"your server refused the owner setup: {e}") from None
        ui.progress(f"owner set up: {passkeys} passkey(s), authenticator app, "
                    f"statistics {'on' if stats else 'off'}, backups: {backup}")
        return _owner(state, backup=backup)

    def _save(self, state: InstallState) -> InstallState:
        self._checkpoint(state)
        return state

    # ----------------------------------------------------------------- password

    async def _password(self, api: OwnerSetupApi, ui: WizardBridge
                        ) -> tuple[str, RecoveryPhrase]:
        error: str | None = None
        for _ in range(MAX_TRIES):
            a = await ui.ask(password_form(error))
            kind = a.picked("password_kind")[0]
            pw = a.secrets["password"]
            vault = a.secrets.get("vault_password") if kind == "advanced" else None
            error = password_problem(a, kind)
            if error:
                continue
            try:
                phrase = await api.create_owner(pw, vault)
            except OwnerSetupError as e:
                error = str(e)
                continue
            ui.progress("owner account and vault created")
            return kind, phrase
        raise NeedsUser("the owner password was not accepted; open the installer window "
                        "and try again")

    async def _show_and_retype(self, phrase: RecoveryPhrase, ui: WizardBridge) -> None:
        words = phrase.split()
        error: str | None = None
        for _ in range(MAX_TRIES):
            await ui.ask(phrase_form(words, error))
            positions = tuple(sorted(self.rng.sample(range(1, len(words) + 1),
                                                     RETYPE_COUNT)))
            a = await ui.ask(retype_form(positions))
            typed = a.picked("words")
            if all(t.strip().lower() == words[p - 1].lower()
                   for t, p in zip(typed, positions, strict=True)):
                self.kit.recovery_phrase = phrase.words
                return
            error = ("The words you typed did not match. Look at the phrase again and "
                     "check the numbers.")
        raise NeedsUser("the recovery phrase was not confirmed; open the installer window "
                        "and try again")

    # ----------------------------------------------------------------- factors

    async def _passkeys(self, api: OwnerSetupApi, ui: WizardBridge,
                        st: OwnerStatus) -> int:
        count = st.passkeys
        error: str | None = None
        for _ in range(MAX_TRIES):
            laptop, phone, link_error = await passkey_links(api)
            a = await ui.ask(passkey_form(laptop, phone, count,
                                          _join(link_error, error)))
            count = (await api.status()).passkeys
            if a.picked("next")[0] == "skip" or count > 0:
                return count
            error = ("No passkey has reached your server yet. Open a link above, finish "
                     "the passkey prompt there, then press Continue, or choose "
                     "\"Continue without a passkey\".")
        raise NeedsUser("no passkey reached your server; open the installer window and add "
                        "one, or choose \"Continue without a passkey\"")

    async def _totp(self, api: OwnerSetupApi, ui: WizardBridge) -> bool:
        error: str | None = None
        enrol = await api.totp_begin()
        for i in range(MAX_TRIES):
            a = await ui.ask(totp_form(enrol.secret.get_secret_value(),
                                       enrol.uri.get_secret_value(), error))
            got = await api.totp_confirm(a.text("code").replace(" ", ""))
            if got.ok:
                self.kit.totp_recovery_codes = got.recovery_codes
                ui.progress("authenticator app added")
                return True
            error = ("That code did not match. Check the time on your phone and type the "
                     "newest 6-digit code.")
            if i == 4:
                enrol = await api.totp_begin()
        raise NeedsUser("the authenticator code was not accepted; open the installer window "
                        "and add the setup key again")

    # ----------------------------------------------------------------- choices

    async def _statistics(self, api: OwnerSetupApi, ui: WizardBridge,
                          current: bool | None) -> bool:
        if current is not None:
            return current
        a = await ui.ask(statistics_form())
        on = a.picked("statistics")[0] == "on"
        await api.set_statistics(on)
        return on

    async def _backup(self, api: OwnerSetupApi, ui: WizardBridge,
                      current: BackupTarget | None) -> BackupTarget:
        if current is not None:
            return current
        error: str | None = None
        for _ in range(MAX_TRIES):
            kind: BackupTarget = ui_pick(await ui.ask(backup_form(error)), "target")  # type: ignore[assignment]
            if kind == "none":
                await ui.ask(no_backup_form())
                got = await api.set_backup("none", {}, {})
            else:
                a = await ui.ask(backup_details_form(kind))
                settings = {k: v for k, v in a.values.items() if isinstance(v, str) and v}
                got = await api.set_backup(kind, settings, dict(a.secrets))
            if got.ok:
                self.kit.restic_password = got.restic_password
                return kind
            error = got.message or "Your server could not reach that backup target."
        raise NeedsUser("the backup target was not accepted; open the installer window "
                        "and check the details")


LINK_UNAVAILABLE = "(not available right now)"


async def passkey_links(api: OwnerSetupApi) -> tuple[str, str, str | None]:
    """Both links, or placeholders and a plain reason: a link problem must never hide
    "Continue without a passkey"."""
    try:
        return await api.passkey_link("laptop"), await api.passkey_link("phone"), None
    except OwnerSetupError as e:
        return LINK_UNAVAILABLE, LINK_UNAVAILABLE, (
            f"Your server could not give a passkey link (its reason: {e}).")


def _join(*parts: str | None) -> str | None:
    text = "\n\n".join(p for p in parts if p)
    return text or None


def _owner(state: InstallState, **changes: object) -> InstallState:
    return state.touch(owner=state.owner.model_copy(update=changes))


def ui_pick(a: Answers, name: str) -> str:
    return a.picked(name)[0]


def _first(*values: Any) -> Any:
    return next((v for v in values if v is not None), None)


def _keep(o: OwnerChoices, *names: str) -> dict[str, object]:
    return {n: getattr(o, n) for n in names}


def password_problem(a: Answers, kind: str) -> str | None:
    pw = a.secret("password")
    if len(pw) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters."
    if a.secrets.get("password_repeat") is None or a.secret("password_repeat") != pw:
        return "The two passwords are not the same."
    if kind == "advanced":
        vp = a.secrets.get("vault_password")
        vr = a.secrets.get("vault_password_repeat")
        if vp is None or len(vp.get_secret_value()) < MIN_PASSWORD:
            return f"Advanced mode: the vault password needs at least {MIN_PASSWORD} characters."
        if vr is None or vr.get_secret_value() != vp.get_secret_value():
            return "The two vault passwords are not the same."
        if vp.get_secret_value() == pw:
            return "Advanced mode: the vault password must differ from the sign-in password."
    return None


async def rotate_phrase(api: OwnerSetupApi, ui: WizardBridge,
                        phase: PhaseId) -> RecoveryPhrase:
    """Issue a new recovery phrase (the old one stops working) after the password."""
    return (await rotate_phrase_with_password(api, ui, phase))[0]


async def rotate_phrase_with_password(api: OwnerSetupApi, ui: WizardBridge, phase: PhaseId
                                      ) -> tuple[RecoveryPhrase, SecretStr]:
    """``rotate_phrase`` plus the password the server just accepted (memory only), so
    the caller does not ask for it twice."""
    error: str | None = None
    for _ in range(MAX_TRIES):
        a = await ui.ask(rotate_form(phase, error))
        pw = a.secrets["password"]
        try:
            return await api.rotate_recovery(pw, a.secrets.get("vault_password")), pw
        except OwnerSetupError as e:
            error = str(e)
    raise PhaseFailed("a new recovery phrase could not be issued")


# --------------------------------------------------------------------- forms


def password_form(error: str | None = None) -> Form:
    return Form(
        id="owner.password", phase="owner", title="Your owner password",
        intro=_err(error, "This password signs you in to your SelfMCP panel and unlocks "
                   "your vault. It is never sent to the AI app that runs this installer. "
                   "Use a long phrase you can remember."),
        fields=(
            FormField(name="password_kind", kind="choice", label="Password mode",
                      default="simple", choices=(
                          Choice(value="simple", label="Simple (recommended)",
                                 hint="one password for sign-in and the vault"),
                          Choice(value="advanced", label="Advanced",
                                 hint="a separate vault password"))),
            FormField(name="password", kind="secret", label="Password",
                      help=f"At least {MIN_PASSWORD} characters."),
            FormField(name="password_repeat", kind="secret", label="Password again"),
            FormField(name="vault_password", kind="secret", required=False,
                      label="Vault password", show_when="password_kind=advanced"),
            FormField(name="vault_password_repeat", kind="secret", required=False,
                      label="Vault password again", show_when="password_kind=advanced"),
        ), submit="Create")


def phrase_form(words: list[str], error: str | None = None) -> Form:
    numbered = "  ".join(f"{i}. {w}" for i, w in enumerate(words, 1))
    return Form(
        id="owner.recovery", phase="owner", title="Your recovery phrase",
        intro=_err(error, "These 24 words unlock your vault if you forget the password. "
                   "Write them on paper now. They are shown here only; the recovery kit "
                   "at the end of the install contains them too."),
        fields=(FormField(name="phrase", kind="info", label="Recovery phrase",
                          default=numbered),
                FormField(name="written", kind="confirm",
                          label="I wrote the 24 words down")))


def retype_form(positions: tuple[int, ...]) -> Form:
    return Form(id="owner.recovery_check", phase="owner", title="Check your recovery phrase",
                intro="Type the words with these numbers from your paper copy.",
                fields=(FormField(name="words", kind="retype_words", label="Words",
                                  positions=positions),), submit="Check")


def rotate_form(phase: PhaseId, error: str | None = None) -> Form:
    return Form(
        id=f"{phase}.recovery_rotate", phase=phase, title="Make a new recovery phrase",
        intro=_err(error, "The installer was restarted, so the recovery phrase it showed "
                   "before is no longer on this computer. Type your owner password to "
                   "make a new phrase; the old one stops working."),
        fields=(FormField(name="password", kind="secret", label="Owner password"),
                FormField(name="vault_password", kind="secret", required=False,
                          label="Vault password",
                          help="Only if you set a separate vault password (Advanced).")),
        submit="Make a new phrase")


NO_PASSKEY_LINKS = ("Your server cannot add passkeys right now, so there is nothing to "
                    "open here. Continue without a passkey: you sign in with your password "
                    "and the authenticator app, and you can add a passkey later in the "
                    "panel.")


def passkey_form(laptop: str, phone: str, count: int, error: str | None = None) -> Form:
    """Never preselects "I added my passkeys" (first real install: it was preselected
    while the server gave no link at all). No links: "Continue without a passkey" is
    preselected, "I added" cannot be picked, and the page says why. Links: the owner
    picks one of the two."""
    have = f"Your server has {count} passkey(s) so far." if count else ""
    links = laptop != LINK_UNAVAILABLE and phone != LINK_UNAVAILABLE
    intro = ("A passkey lets you approve actions with your fingerprint or face instead of "
             "a code. Add one on this computer and one on your phone. " + have
             if links else NO_PASSKEY_LINKS + (" " + have if have else ""))
    link_fields = (
        FormField(name="laptop_link", kind="info", label="This computer", default=laptop,
                  help="Open this link and follow your browser's passkey prompt."),
        FormField(name="phone_link", kind="info", label="Your phone", default=phone,
                  help="Open this link here and choose \"use a phone or tablet\" in the "
                       "prompt, then scan the code with your phone."),
    ) if links else ()
    return Form(
        id="owner.passkeys", phase="owner", title="Passkeys",
        intro=_err(error, intro),
        fields=(
            *link_fields,
            FormField(name="next", kind="choice", label="When you are done",
                      default=None if links else "skip",
                      choices=(Choice(value="done", label="I added my passkeys",
                                      disabled=not links,
                                      hint=None if links else "no passkey link right now"),
                               Choice(value="skip", label="Continue without a passkey",
                                      hint="the authenticator app is then your only "
                                           "second factor; some vault actions need a "
                                           "passkey and stay unavailable"))),
        ))


def totp_form(secret: str, uri: str, error: str | None = None) -> Form:
    grouped = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
    return Form(
        id="owner.totp", phase="owner", title="Authenticator app",
        intro=_err(error, "Add SelfMCP to an authenticator app (for example the one built "
                   "into your phone's password manager). It is the backup way to sign in."),
        fields=(
            FormField(name="setup_key", kind="info", label="Setup key", default=grouped,
                      help="Type this key into the app, or open the link below on a "
                           "device that has the app."),
            FormField(name="setup_link", kind="info", label="Setup link", default=uri),
            FormField(name="code", kind="text", label="The 6-digit code the app shows"),
        ), submit="Check code")


def statistics_form() -> Form:
    return Form(
        id="owner.statistics", phase="owner", title=statistics.TITLE,
        intro=statistics.DISCLOSURE,
        fields=(FormField(name="statistics", kind="choice", label="Send minimal usage "
                          "statistics?", default="on", choices=(
                              Choice(value="on", label="Yes, send them"),
                              Choice(value="off", label="No, send nothing"))),))


def backup_form(error: str | None = None) -> Form:
    return Form(
        id="owner.backup", phase="owner", title="Backups",
        intro=_err(error, "Your server makes an encrypted backup every night to storage you "
                   "choose. Without backups, a broken server means lost notes and vault, "
                   "and the installer will not offer to clean up your old files."),
        fields=(FormField(name="target", kind="choice", label="Where to keep backups",
                          choices=(
                              Choice(value="s3", label="Amazon S3 or S3-compatible storage"),
                              Choice(value="b2", label="Backblaze B2"),
                              Choice(value="r2", label="Cloudflare R2"),
                              Choice(value="sftp", label="My own SFTP server"),
                              Choice(value="none", label="No backups for now"))),))


def no_backup_form() -> Form:
    return Form(
        id="owner.backup_none", phase="owner", title="No backups",
        intro="You can add a backup target later in the panel.",
        fields=(FormField(name="no_backups", kind="confirm",
                          label="I understand: without backups my data is lost if the "
                                "server breaks, and local cleanup stays off"),))


def backup_details_form(kind: str) -> Form:
    fields = tuple(
        FormField(name=name, kind="secret" if secret else "text", label=label,
                  required=(kind, name) not in OPTIONAL_BACKUP)
        for name, label, secret in BACKUP_FIELDS[kind])
    return Form(id=f"owner.backup_{kind}", phase="owner", title="Backup storage details",
                intro="Your server checks these right away. The secret goes to your vault.",
                fields=fields, submit="Check and save")

