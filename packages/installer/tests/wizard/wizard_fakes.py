"""Fakes for the wizard and flow tests: an in-memory owner-setup server, a command runner
that plays Docker/WSL/icacls, and answer scripts for ``FakeWizard``. Every secret-shaped
value is built at runtime (gitleaks runs over the history)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from selfmcp_installer.contracts.ui import Answers, Form
from selfmcp_installer.daemon import Completed, Host
from selfmcp_installer.wizard.owner_api import (
    BackupResult,
    OwnerSetupError,
    OwnerStatus,
    RecoveryPhrase,
    TotpConfirmed,
    TotpEnrollment,
)

WORDS = ("acid", "bench", "cabin", "delta", "eagle", "fabric", "galaxy", "harbor",
         "island", "jacket", "kettle", "ladder", "magnet", "napkin", "orbit", "pencil",
         "quartz", "rabbit", "saddle", "tunnel", "umbrella", "velvet", "walnut", "yellow")
WORDS2 = tuple(reversed(WORDS))
GOOD_PASSWORD = "correct-horse-" + "battery-staple"
GOOD_CODE = "".join(str(i) for i in (1, 2, 3, 4, 5, 6))
SERVER = "https://hub.example.test"


def fake_secret(prefix: str = "r", n: int = 24) -> str:
    return prefix + "".join("abcdefghjkmnpqrstuvwxyz23456789"[(i * 7) % 31] for i in range(n))


@dataclass
class FakeOwnerApi:
    owner_exists: bool = False
    password_kind: str | None = None
    passkeys: int = 0
    totp: bool = False
    statistics: bool | None = None
    backup: str | None = None
    refuse_backup: list[str] = field(default_factory=list)
    fail_all: str | None = None
    phrase: tuple[str, ...] = WORDS
    calls: list[str] = field(default_factory=list)
    password: str | None = None
    backup_settings: dict[str, Any] = field(default_factory=dict)
    link_error: str | None = None  # passkey_link refuses with this reason
    link_url: str | None = None  # passkey link base (default: the cloud server)
    no_kit_endpoints: bool = False  # an older server without the kit refill calls
    restic: str | None = None

    def _c(self, name: str) -> None:
        self.calls.append(name)
        if self.fail_all:
            raise OwnerSetupError(self.fail_all)

    async def status(self) -> OwnerStatus:
        self._c("status")
        return OwnerStatus(self.owner_exists, self.password_kind,  # type: ignore[arg-type]
                           self.passkeys, self.totp, self.statistics,
                           self.backup)  # type: ignore[arg-type]

    async def create_owner(self, password: SecretStr,
                           vault_password: SecretStr | None) -> RecoveryPhrase:
        self._c("create_owner")
        if self.owner_exists:
            raise OwnerSetupError("owner already exists")
        self.owner_exists = True
        self.password = password.get_secret_value()
        self.password_kind = "advanced" if vault_password else "simple"
        return RecoveryPhrase(SecretStr(" ".join(self.phrase)))

    async def passkey_link(self, device: str) -> str:
        self._c(f"passkey_link:{device}")
        if self.link_error:
            raise OwnerSetupError(self.link_error)
        return f"{self.link_url or SERVER}/setup/passkey?device={device}"

    async def totp_begin(self) -> TotpEnrollment:
        self._c("totp_begin")
        s = fake_secret("J", 32).upper()
        return TotpEnrollment(SecretStr(s), SecretStr(f"otpauth://totp/SelfMCP:owner?secret={s}"))

    async def totp_confirm(self, code: str) -> TotpConfirmed:
        self._c("totp_confirm")
        if code != GOOD_CODE:
            return TotpConfirmed(False)
        self.totp = True
        return TotpConfirmed(True, tuple(SecretStr(fake_secret("c", 10)) for _ in range(3)))

    async def set_statistics(self, enabled: bool) -> None:
        self._c("set_statistics")
        self.statistics = enabled

    async def set_backup(self, kind: str, settings: Mapping[str, str],
                         secrets: Mapping[str, SecretStr]) -> BackupResult:
        self._c("set_backup")
        if self.refuse_backup:
            return BackupResult(False, self.refuse_backup.pop(0))
        self.backup = kind
        self.backup_settings = {"kind": kind, **settings,
                                **{k: v.get_secret_value() for k, v in secrets.items()}}
        self.restic = None if kind == "none" else fake_secret("p", 32)
        return BackupResult(True, None, SecretStr(self.restic) if self.restic else None)

    async def rotate_recovery(self, password: SecretStr,
                              vault_password: SecretStr | None = None) -> RecoveryPhrase:
        self._c("rotate_recovery")
        if password.get_secret_value() != self.password:
            raise OwnerSetupError("wrong password")
        self.phrase = WORDS2
        return RecoveryPhrase(SecretStr(" ".join(self.phrase)))

    def _kit_call(self, name: str, password: SecretStr) -> None:
        self._c(name)
        if self.no_kit_endpoints:
            raise OwnerSetupError("server refused (HTTP 404)")
        if password.get_secret_value() != self.password:
            raise OwnerSetupError("wrong password")

    async def backup_password(self, password: SecretStr) -> SecretStr:
        self._kit_call("backup_password", password)
        if not self.restic:
            raise OwnerSetupError("no backup target is set")
        return SecretStr(self.restic)

    async def new_totp_codes(self, password: SecretStr) -> tuple[SecretStr, ...]:
        self._kit_call("new_totp_codes", password)
        return tuple(SecretStr(fake_secret("n", 10)) for _ in range(3))


def info(form: Form, name: str) -> str:
    v = form.field(name).default
    assert isinstance(v, str)
    return v


def phrase_words(form: Form) -> list[str]:
    """Read the numbered phrase from an ``owner.recovery`` form like a person would."""
    parts = info(form, "phrase").split()
    return [p for p in parts if not p.endswith(".")]


class PhraseMemory:
    """Remembers the last phrase shown, then answers the retype form correctly (or not)."""

    def __init__(self, wrong_first: int = 0) -> None:
        self.words: list[str] = []
        self.wrong = wrong_first

    def shown(self, form: Form) -> Answers:
        self.words = phrase_words(form)
        return Answers(form.id, {"written": True})

    def retype(self, form: Form) -> Answers:
        positions = form.field("words").positions
        typed = tuple(self.words[p - 1].upper() for p in positions)
        if self.wrong > 0:
            self.wrong -= 1
            typed = tuple("nope" for _ in positions)
        return Answers(form.id, {"words": typed})


def owner_script(*, kind: str = "simple", backup: str = "s3", wrong_retype: int = 0,
                 memory: PhraseMemory | None = None, api: FakeOwnerApi | None = None,
                 statistics: str = "on") -> dict[str, Any]:
    mem = memory or PhraseMemory(wrong_retype)
    pw = SecretStr(GOOD_PASSWORD)
    password: dict[str, Any] = {"password_kind": kind, "password": pw,
                                "password_repeat": pw}
    if kind == "advanced":
        vp = SecretStr("another-long-" + "vault-phrase")
        password |= {"vault_password": vp, "vault_password_repeat": vp}

    def passkeys(form: Form) -> Answers:
        if api is not None:
            api.passkeys = 2  # the owner registered on the server's page meanwhile
        return Answers(form.id, {"next": "done"})

    script: dict[str, Any] = {
        "owner.password": password,
        "owner.recovery": mem.shown, "owner.recovery_check": mem.retype,
        "owner.passkeys": passkeys,
        "owner.totp": {"code": GOOD_CODE},
        "owner.statistics": {"statistics": statistics},
        "owner.backup": {"target": backup},
        "owner.backup_none": {"no_backups": True},
        "owner.backup_s3": {"bucket": "notes-backup", "access_key_id": "AKEXAMPLEID",
                            "secret_access_key": SecretStr(fake_secret("s", 40))},
    }
    return script


def repeat(n: int, value: Any) -> list[Any]:
    return [value for _ in range(n)]


class FakeRunner:
    """Answers commands by their first words; records every call."""

    def __init__(self, table: Mapping[tuple[str, ...], Completed | Callable[..., Completed]]
                 | None = None) -> None:
        self.table = dict(table or {})
        self.calls: list[tuple[list[str], bytes | None]] = []

    def __call__(self, argv: Sequence[str], *, input: bytes | None = None,
                 timeout: float = 60.0) -> Completed:
        argv = list(argv)
        self.calls.append((argv, input))
        best: tuple[str, ...] | None = None
        for key in self.table:
            if tuple(argv[:len(key)]) == key and (best is None or len(key) > len(best)):
                best = key
        if best is None:
            return Completed(0, b"", b"")
        got = self.table[best]
        return got(argv) if callable(got) else got

    def argvs(self, first: str | None = None) -> list[list[str]]:
        return [a for a, _ in self.calls if first is None or a[0] == first]


def windows_host(home: Path, runner: FakeRunner | None = None, **kw: Any) -> Host:
    env = {"USERPROFILE": str(home), "USERNAME": "owner", "APPDATA": str(home / "AppData"
                                                                         / "Roaming"),
           "LOCALAPPDATA": str(home / "AppData" / "Local")}
    env.update(kw.pop("env", {}))
    return Host(kind="windows", env=env, runner=runner or FakeRunner(), **kw)


def mac_host(home: Path, runner: FakeRunner | None = None, **kw: Any) -> Host:
    env = {"HOME": str(home), "USER": "owner"}
    env.update(kw.pop("env", {}))
    return Host(kind="macos", env=env, runner=runner or FakeRunner(), **kw)


def token_like() -> str:
    """A known-prefix token built by a call, so no constant (not even in .pyc) holds it."""
    return "".join(("gh", "p_", "A1b2C3d4" * 5))
