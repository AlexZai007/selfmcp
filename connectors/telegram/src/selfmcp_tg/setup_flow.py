"""``__setup``: phone -> login code -> optional cloud password -> optional bot binding.

The login runs here, inside the connector, so the session never exists on the owner's
laptop (ARCH §4.15). ``done`` returns the new session as the ``session`` secret output;
core vaults it and restarts the service with it. Nothing typed here is stored or logged.

Bot binding (ADR 0020 #25): with a bot token configured, setup shows a one-time code; the
owner sends ``/start <code>`` to the bot within 10 minutes, from a private chat. The
sender's user id becomes the ``bot_owner`` secret output. ``/start`` without the code, a
wrong or expired code, a group chat or another bot are ignored: nothing is bound and the
bot stays silent. Wrong codes are counted per sender: after ``BIND_MAX_WRONG`` a sender is
ignored for the rest of that code's life, and nobody else is affected, so a stranger who
found the bot cannot void the owner's code. Only ``BIND_MAX_WRONG_TOTAL`` wrong codes from
all senders together (at least 50 accounts) rotate it.
"""

from __future__ import annotations

import asyncio
import hmac
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from selfmcp_connector_sdk import log
from selfmcp_connector_sdk import setup as sdk
from selfmcp_tg import adapter as A
from selfmcp_tg.botapi import BotApi, BotApiError
from selfmcp_tg.settings import Settings

FLOW_TTL_S = 30 * 60
MAX_FLOWS = 3
MAX_TRIES = 5
BIND_TTL_S = 10 * 60
BIND_MAX_WRONG = 10  # per sender
BIND_MAX_WRONG_TOTAL = 500  # all senders together: bounds guesses and memory per code
BIND_POLLS = 3
BIND_POLL_GAP_S = 1.0
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
_START = re.compile(r"^/start(?:@[A-Za-z0-9_]{1,64})?(?:\s+(\S{1,64}))?\s*$")
SENT, SKIP = "I sent it", "Finish without notifications"
logger = log.get_logger("telegram.setup")


def new_code() -> str:
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    return raw[:4] + "-" + raw[4:]


def _norm(code: str) -> str:
    return code.replace("-", "").upper()


@dataclass
class _Bind:
    code: str
    expires: float
    username: str
    offset: int = 0
    wrong: dict[int, int] = field(default_factory=dict)  # sender id -> wrong codes sent
    wrong_total: int = 0


@dataclass
class _Flow:
    created: float
    adapter: A.TelegramAdapter | None = None
    phone: str | None = None
    stage: str = "phone"  # phone | code | password | bot_bind
    tries: int = 0
    account: A.Account | None = None
    new_session: str = ""
    bind: _Bind | None = None


def _phone_step(message: str = "", retry: int | None = None) -> dict[str, Any]:
    return sdk.need_input(
        "phone", "Phone number",
        {"phone": sdk.text_field("Phone", description="International format, with +",
                                 pattern=r"^\+[0-9]{7,15}$")},
        message=message or "Enter the phone number of the Telegram account to connect.",
        retry_after_s=retry)


def _code_step(message: str = "", retry: int | None = None) -> dict[str, Any]:
    return sdk.need_input(
        "code", "Login code", {"code": sdk.text_field("Code", pattern=r"^[0-9]{4,8}$")},
        message=message or ("Telegram sent a login code to your Telegram app (or by SMS). "
                            "Type it here. Never send this code to anyone in a chat."),
        sensitive=True, retry_after_s=retry)


def _password_step(message: str = "", retry: int | None = None) -> dict[str, Any]:
    return sdk.need_input(
        "password", "Two-step verification password",
        {"password": sdk.password_field("Password")},
        message=message or "Telegram asks for your cloud password.", retry_after_s=retry)


def _bind_step(bind: _Bind, message: str = "") -> dict[str, Any]:
    text = (f"To get notifications, open a private chat with @{bind.username} in Telegram "
            f"and send this message within 10 minutes: /start {bind.code}")
    return sdk.need_input("bot_bind", "Notification bot",
                          {"action": sdk.choice_field("Next", [SENT, SKIP])},
                          message=f"{message} {text}".strip())


def _bot_failed_step() -> dict[str, Any]:
    return sdk.need_input(
        "bot_bind", "Notification bot",
        {"action": sdk.choice_field("Next", ["Try again", SKIP])},
        message="Telegram did not accept the bot token, or the bot cannot be reached.")


class SetupFlows:
    def __init__(self, settings: Settings, factory: A.AdapterFactory, *,
                 bot: BotApi | None = None,
                 current_account: Callable[[], Awaitable[A.Account | None]] | None = None,
                 claim: Callable[[], str | None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.s = settings
        self.factory = factory
        self.bot = bot
        self.current_account = current_account
        self.claim = claim  # takes the instance lock; a reason = another copy runs
        self.clock = clock
        self.sleep = sleep
        self.flows: dict[str, _Flow] = {}

    # ---- flow bookkeeping
    async def _drop(self, session: str) -> None:
        flow = self.flows.pop(session, None)
        if flow is not None and flow.adapter is not None:
            with suppress(Exception):
                await flow.adapter.disconnect()

    async def _prune(self) -> None:
        now = self.clock()
        for sid in [s for s, f in self.flows.items() if now - f.created > FLOW_TTL_S]:
            await self._drop(sid)
        while len(self.flows) >= MAX_FLOWS:
            await self._drop(min(self.flows, key=lambda s: self.flows[s].created))

    async def close(self) -> None:
        for sid in list(self.flows):
            await self._drop(sid)

    # ---- entry point
    async def step(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            req = sdk.parse_request(arguments)
        except ValueError as exc:
            return sdk.error(str(exc), restart=True)
        refused = self.claim() if self.claim is not None else None
        if refused is not None:  # ADR 0020 #8: a second copy never connects, setup included
            await self.close()
            return sdk.error(f"Setup is not possible here: {refused}.")
        answers = {k: str(v) if k == "password" else str(v).strip()
                   for k, v in req.answers.items()
                   if isinstance(v, str | int) and not isinstance(v, bool)}
        for key in ("code", "password"):
            log.register_secret(answers.get(key, ""))
        try:
            if req.step is None:
                return await self._begin(req.session)
            flow = self.flows.get(req.session)
            if flow is None or self.clock() - flow.created > FLOW_TTL_S \
                    or req.step != flow.stage:
                await self._drop(req.session)
                return sdk.error("This setup expired. Start again.", restart=True)
            handler = {"phone": self._phone, "code": self._code, "password": self._password,
                       "bot_bind": self._bot_bind}[flow.stage]
            return await handler(req.session, flow, answers)
        except A.FloodWait as exc:
            return self._waiting(self.flows.get(req.session), exc.seconds)
        except A.AdapterError as exc:
            await self._drop(req.session)
            return sdk.error(f"Telegram refused: {exc}", restart=False)
        except (OSError, TimeoutError):
            await self._drop(req.session)
            return sdk.error("Telegram cannot be reached right now. Try again later.")

    def _waiting(self, flow: _Flow | None, seconds: int) -> dict[str, Any]:
        msg = "Telegram asks to wait before the next attempt."
        stage = flow.stage if flow is not None else "phone"
        make = {"code": _code_step, "password": _password_step}.get(stage, _phone_step)
        return make(msg, seconds)

    async def _begin(self, session: str) -> dict[str, Any]:
        await self._drop(session)
        if not self.s.api_id or not self.s.api_hash:
            return sdk.error("Fill in the API ID and the API hash first.")
        await self._prune()
        flow = self.flows[session] = _Flow(created=self.clock())
        account = await self._existing_account(flow)
        if account is not None:  # already logged in: only the bot may need binding
            flow.account = account
            return await self._after_login(session, flow)
        return _phone_step()

    async def _existing_account(self, flow: _Flow) -> A.Account | None:
        if not self.s.session:
            return None
        if self.current_account is not None:
            running = await self.current_account()
            if running is not None:
                return running
        probe = self.factory(self.s.session)
        try:
            await probe.connect()
            return await probe.me() if await probe.is_authorized() else None
        except A.NotAuthorized:
            return None
        finally:
            with suppress(Exception):
                await probe.disconnect()

    # ---- login
    async def _phone(self, session: str, flow: _Flow, answers: dict[str, str]) -> dict[str, Any]:
        phone = answers.get("phone", "").replace(" ", "").replace("-", "")
        if not re.fullmatch(r"\+[0-9]{7,15}", phone):
            return _phone_step("Use the international format, for example +15550100001.")
        if flow.adapter is None:
            flow.adapter = self.factory("")
            await flow.adapter.connect()
        try:
            await flow.adapter.send_code(phone)
        except A.PhoneInvalid:
            return _phone_step("Telegram does not know this phone number.")
        flow.phone, flow.stage, flow.tries = phone, "code", 0
        return _code_step()

    async def _code(self, session: str, flow: _Flow, answers: dict[str, str]) -> dict[str, Any]:
        assert flow.adapter is not None and flow.phone is not None
        flow.tries += 1
        try:
            flow.account = await flow.adapter.sign_in_code(flow.phone, answers.get("code", ""))
        except A.PasswordNeeded:
            flow.stage, flow.tries = "password", 0
            return _password_step()
        except A.CodeInvalid:
            if flow.tries >= MAX_TRIES:
                await self._drop(session)
                return sdk.error("Too many wrong codes. Start again.", restart=True)
            return _code_step("Wrong code, try again.")
        except A.CodeExpired:
            await self._drop(session)
            return sdk.error("The code expired. Start again.", restart=True)
        return await self._logged_in(session, flow)

    async def _password(self, session: str, flow: _Flow,
                        answers: dict[str, str]) -> dict[str, Any]:
        assert flow.adapter is not None
        flow.tries += 1
        try:
            flow.account = await flow.adapter.sign_in_password(answers.get("password", ""))
        except A.PasswordInvalid:
            if flow.tries >= MAX_TRIES:
                await self._drop(session)
                return sdk.error("Too many wrong passwords. Start again.", restart=True)
            return _password_step("Wrong password, try again.")
        except A.CodeExpired:
            await self._drop(session)
            return sdk.error("The login expired. Start again.", restart=True)
        return await self._logged_in(session, flow)

    async def _logged_in(self, session: str, flow: _Flow) -> dict[str, Any]:
        assert flow.adapter is not None
        flow.new_session = flow.adapter.export_session()
        log.register_secret(flow.new_session)
        return await self._after_login(session, flow)

    async def _after_login(self, session: str, flow: _Flow) -> dict[str, Any]:
        if self.bot is not None and self.s.bot_owner_id is None:
            return await self._issue_code(flow)
        return await self._done(session, flow, bot_owner=None)

    async def _done(self, session: str, flow: _Flow, *, bot_owner: int | None) -> dict[str, Any]:
        outs: dict[str, str] = {}
        if flow.new_session:
            outs["session"] = flow.new_session
        if bot_owner is not None:
            outs["bot_owner"] = str(bot_owner)
        label = flow.account.label if flow.account is not None else None
        await self._drop(session)
        return sdk.done(account_label=label, secret_outputs=outs)

    # ---- bot binding
    async def _issue_code(self, flow: _Flow, message: str = "") -> dict[str, Any]:
        assert self.bot is not None
        flow.stage = "bot_bind"
        try:
            me = await self.bot.get_me()
            pending = await self.bot.get_updates(0)
        except BotApiError:
            flow.bind = None
            return _bot_failed_step()
        # everything sent before the code existed is dropped unread
        offset = max((int(u.get("update_id", 0)) for u in pending), default=-1) + 1
        flow.bind = _Bind(code=new_code(), expires=self.clock() + BIND_TTL_S,
                          username=str(me.get("username") or "your bot")[:64], offset=offset)
        return _bind_step(flow.bind, message)

    def _match(self, bind: _Bind, update: dict[str, Any]) -> int | None:
        """The sender's user id if this update is ``/start <code>`` in a private chat."""
        msg = update.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("text"), str):
            return None
        m = _START.match(msg["text"])
        sender, chat = msg.get("from"), msg.get("chat")
        if m is None or not isinstance(sender, dict) or not isinstance(chat, dict):
            return None
        uid = sender.get("id")
        if not isinstance(uid, int) or isinstance(uid, bool) or sender.get("is_bot") \
                or chat.get("type") != "private" or chat.get("id") != uid:
            return None
        given = m.group(1)
        if given is None:
            return None  # bare /start: ignored, not even counted
        if bind.wrong.get(uid, 0) >= BIND_MAX_WRONG:
            return None  # this sender used up its guesses for this code, right or wrong
        if not hmac.compare_digest(_norm(given).encode(), _norm(bind.code).encode()):
            bind.wrong[uid] = bind.wrong.get(uid, 0) + 1
            bind.wrong_total += 1
            return None
        return uid

    async def _bot_bind(self, session: str, flow: _Flow,
                        answers: dict[str, str]) -> dict[str, Any]:
        assert self.bot is not None
        action = answers.get("action", "")
        if action == SKIP:
            return await self._done(session, flow, bot_owner=None)
        bind = flow.bind
        if bind is None:
            return await self._issue_code(flow)
        if self.clock() > bind.expires:
            return await self._issue_code(flow, "That code expired; here is a new one.")
        try:
            for attempt in range(BIND_POLLS):
                if attempt:
                    await self.sleep(BIND_POLL_GAP_S)
                for upd in await self.bot.get_updates(bind.offset):
                    if isinstance(upd.get("update_id"), int):
                        bind.offset = max(bind.offset, upd["update_id"] + 1)
                    uid = self._match(bind, upd)
                    if uid is None:
                        continue
                    await self.bot.get_updates(bind.offset)  # confirm what was read
                    with suppress(BotApiError):
                        await self.bot.send_message(
                            uid, "This chat will now receive notifications from your hub.")
                    logger.info("notification bot bound")
                    return await self._done(session, flow, bot_owner=uid)
                if bind.wrong_total >= BIND_MAX_WRONG_TOTAL:
                    return await self._issue_code(
                        flow, "Too many wrong codes were sent to the bot; here is a new one.")
        except BotApiError:
            return _bot_failed_step()
        return _bind_step(bind, "No message with this code has arrived yet.")
