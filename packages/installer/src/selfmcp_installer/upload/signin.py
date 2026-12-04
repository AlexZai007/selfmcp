"""Owner sign-in for the installer API (ADR 0071): the owner's password and a fresh code
from the authenticator app, typed in the local wizard, become an ``OwnerSession``.

The server accepts nothing else for the calls that register this computer or issue
tokens bound to it (ADR 0004 #3), and asks again (``reauth``) when the sign-in is more
than an hour old for those calls or the server restarted. The password is sent once and
kept nowhere: not in the state, the log, or this object.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from selfmcp_installer.contracts.phase import NeedsUser
from selfmcp_installer.contracts.types import PhaseId
from selfmcp_installer.contracts.ui import Form, FormField, WizardBridge
from selfmcp_installer.device.hub import HubError, OwnerSession

if TYPE_CHECKING:
    from selfmcp_installer.upload.http import HttpInstallerApi

MAX_TRIES = 5


def signin_form(phase: PhaseId, error: str | None, *, vault_field: bool) -> Form:
    intro = ("Sign in to your SelfMCP server so the installer can move your notes and "
             "settings and register this computer: your owner password and the current "
             "6-digit code from your authenticator app.")
    if error:
        intro = f"{error}\n\n{intro}"
    fields = [FormField(name="password", kind="secret", label="Owner password"),
              FormField(name="code", kind="text", label="Authenticator code")]
    if vault_field:
        fields.append(FormField(name="vault_password", kind="secret", required=False,
                                label="Vault password (only if you chose a separate one)"))
    return Form(id="upload.signin", phase=phase, title="Sign in to your server",
                intro=intro, fields=tuple(fields), submit="Sign in")


class WizardSignIn:
    """``OwnerSessionSource`` that asks the wizard; also the API's ``reauth``."""

    def __init__(self, api: HttpInstallerApi, ui: Callable[[], WizardBridge | None],
                 phase: Callable[[], PhaseId | None]) -> None:
        self.api, self._ui, self._phase = api, ui, phase

    async def __call__(self) -> OwnerSession:
        ui = self._ui()
        if ui is None:
            raise NeedsUser("sign in to your server in the SelfMCP installer window (run: "
                            "selfmcp-install resume)")
        phase = self._phase() or "upload"
        error: str | None = None
        vault_field = False
        for _ in range(MAX_TRIES):
            a = await ui.ask(signin_form(phase, error, vault_field=vault_field))
            vault: Any = a.secrets.get("vault_password")
            try:
                sess = await self.api.sign_in(a.secrets["password"], a.text("code"),
                                              vault if vault and vault.get_secret_value()
                                              else None)
            except HubError as e:
                error = str(e)
                vault_field = vault_field or "vault password" in error
                continue
            ui.progress("signed in to your server")
            return sess
        raise NeedsUser("signing in to your server failed several times; check the "
                        "password and the authenticator code, then press Retry")
