"""Multi-step login fixture (PLAN M2a C3; ARCH §4.6).

``__setup`` walks phone -> code -> password -> done, like a messenger login, and returns a
fresh ``session`` secret output. Fixed test values (no real account anywhere):

- phone: any ``+1555`` number; ``+15550000000`` answers ``retry_after_s`` (flood wait)
- code: ``24680``; anything else asks again with a message (3 tries, then error + restart)
- password: ``fixture-cloud-pass``

With ``--leak-to-stderr true`` the fixture prints every raw answer and the session to
stderr, so core's scrubber tests can prove nothing planted reaches a log.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from dataclasses import dataclass, field
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from selfmcp_connector_sdk import bridge, log
from selfmcp_connector_sdk import setup as sdk_setup

PHONE_PREFIX = "+1555"
FLOOD_PHONE = "+15550000000"
FLOOD_WAIT_S = 30
CODE = "24680"
PASSWORD = "fixture-cloud-pass"  # noqa: S105 - fixture value, not a secret
MAX_CODE_TRIES = 3
SESSION_PREFIX = "fxsess_"

logger = log.get_logger("fx-login")


@dataclass
class _Flow:
    phone: str | None = None
    code_ok: bool = False
    code_tries: int = 0
    answers_seen: list[str] = field(default_factory=list, repr=False)


def _phone_step(message: str = "") -> dict[str, Any]:
    return sdk_setup.need_input(
        "phone", "Phone number", {"phone": sdk_setup.text_field(
            "Phone", description="International format, e.g. +15550100001",
            pattern=r"^\+[0-9]{7,15}$")},
        message=message or "Enter the phone number of the fixture account.")


def _code_step(message: str = "") -> dict[str, Any]:
    return sdk_setup.need_input(
        "code", "Login code", {"code": sdk_setup.text_field("Code", pattern=r"^[0-9]{5}$")},
        message=message or "Enter the 5-digit code the fixture service sent.")


def _password_step(message: str = "") -> dict[str, Any]:
    return sdk_setup.need_input(
        "password", "Two-step verification password",
        {"password": sdk_setup.password_field("Password")},
        message=message or "The fixture account has a cloud password.")


def _mask(phone: str) -> str:
    return phone[:2] + "*" * max(0, len(phone) - 6) + phone[-4:]


class LoginFixture:
    def __init__(self, *, leak_to_stderr: bool = False) -> None:
        self.leak = leak_to_stderr
        self.flows: dict[str, _Flow] = {}

    def _note(self, flow: _Flow, value: str) -> None:
        log.register_secret(value)
        flow.answers_seen.append(value)
        if self.leak:  # deliberate: proves core scrubs runner stderr (ADR 0020 #18)
            print(f"fx-login raw answer: {value}", file=sys.stderr, flush=True)

    def step(self, arguments: dict[str, Any]) -> dict[str, Any]:
        req = sdk_setup.parse_request(arguments)
        flow = self.flows.setdefault(req.session, _Flow())
        answers = {k: v for k, v in req.answers.items() if isinstance(v, str)}
        for v in answers.values():
            self._note(flow, v)
        if req.step is None:
            self.flows[req.session] = _Flow()
            return _phone_step()
        if req.step == "phone":
            phone = answers.get("phone", "").strip()
            if phone == FLOOD_PHONE:
                r = _phone_step("Too many attempts. Wait, then try again.")
                r["retry_after_s"] = FLOOD_WAIT_S
                return r
            if not phone.startswith(PHONE_PREFIX):
                return _phone_step("This fixture only knows +1555 numbers.")
            flow.phone = phone
            return _code_step()
        if req.step == "code":
            if flow.phone is None:
                return sdk_setup.error("Start again from the phone number.", restart=True)
            flow.code_tries += 1
            if answers.get("code", "").strip() != CODE:
                if flow.code_tries >= MAX_CODE_TRIES:
                    self.flows.pop(req.session, None)
                    return sdk_setup.error("Too many wrong codes.", restart=True)
                return _code_step("Wrong code, try again.")
            flow.code_ok = True
            return _password_step()
        if req.step == "password":
            if not flow.code_ok or flow.phone is None:
                return sdk_setup.error("Start again from the phone number.", restart=True)
            if answers.get("password", "") != PASSWORD:
                return _password_step("Wrong password, try again.")
            session = SESSION_PREFIX + secrets.token_urlsafe(24)
            self._note(flow, session)
            label = _mask(flow.phone)
            self.flows.pop(req.session, None)
            return sdk_setup.done(account_label=label, secret_outputs={"session": session})
        return sdk_setup.error(f"Unknown step {req.step!r}.", restart=True)


def build_server(*, leak_to_stderr: bool = False) -> MCPServer:
    fx = LoginFixture(leak_to_stderr=leak_to_stderr)
    srv = MCPServer("fx-login", version="0.1.0")
    srv.fixture = fx  # type: ignore[attr-defined]  # tests reach the flow state

    @srv.tool(name="__setup", description="Reserved: interactive login driven by core.")
    def setup_tool(session: str, step: str | None = None,
                   answers: dict[str, Any] | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"session": session, "step": step, "answers": answers or {}}
        try:
            return fx.step(args)
        except ValueError as exc:
            return sdk_setup.error(str(exc), restart=True)

    @srv.tool(name="__health", description="Reserved: health probe for core.")
    def health() -> dict[str, Any]:
        ok = os.environ.get("FX_LOGIN_SESSION", "").startswith(SESSION_PREFIX)
        return {"status": "ok" if ok else "auth_required"}

    @srv.tool(description="Which fixture account is logged in.",
              annotations=ToolAnnotations(readOnlyHint=True))
    def whoami() -> str:
        sess = os.environ.get("FX_LOGIN_SESSION", "")
        if not sess.startswith(SESSION_PREFIX):
            raise ToolError("Not logged in: the owner must finish setup.")
        log.register_secret(sess)
        return "logged in as the fixture account"

    @srv.tool(description="Rotate the login session through the bridge secret_update message.")
    def rotate_session() -> str:
        new = SESSION_PREFIX + secrets.token_urlsafe(24)
        log.register_secret(new)
        try:
            bridge.secret_update("session", new)
        except bridge.BridgeError as exc:
            raise ToolError(f"bridge unavailable: {exc}") from None
        return "session rotated"

    return srv


def _bool(v: str) -> bool:
    return v.strip().lower() in {"1", "true", "yes"}


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="selfmcp_fx_login")
    p.add_argument("--leak-to-stderr", default="false")
    a = p.parse_args(argv)
    build_server(leak_to_stderr=_bool(a.leak_to_stderr)).run()
