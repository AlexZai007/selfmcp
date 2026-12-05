"""``OwnerBot``: the owner's own Telegram bot pushes Inbox items and decides them (ADR 0102).

Rules enforced here, in one place:
- one chat only: the private chat that sent the one-time code (10 min, wrong codes counted
  per sender); every other chat, user, group or bot is ignored;
- every button is ``op|ref|exp|mac``: HMAC-SHA256 under a server sub-key over the op, a
  random ref, the expiry (10 min) and the bound chat and bot; a ref is used once;
- Approve is offered and honoured only where the owner chose "Telegram is enough" for
  that class of action, and only for ``BOT_ACTIONS``; otherwise "Open in panel";
- the message shows what the approve page shows (core titles, scrubbed values), never a
  secret; a reveal's value goes to the AI that asked, never to Telegram;
- every decision is written to the activity log ("via Telegram").
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import secrets
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import BOT_ACTIONS, ApprovalError, b64url
from selfmcp_server.modules.owner_bot.botapi import BotApi, BotApiError, looks_like_token
from selfmcp_server.modules.owner_bot.items import Item, Sources, render_pending
from selfmcp_server.modules.owner_bot.state import BotState, StateStore
from selfmcp_server.modules.owner_bot.tokens import TokenStore

log = logging.getLogger(__name__)

CODE_TTL_S = 600
BUTTON_TTL_S = 600
MAX_WRONG = 5
SCAN_S = 3.0
MAX_PUSH_PER_SCAN = 20
KEEP_CLOSED_S = 7 * 86400
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
OPS = {"a": "approve", "r": "reject", "x": "dismiss"}

HELP = ("This is your SelfMCP bot. It sends you what waits in your Inbox, with buttons to "
        "approve or reject. Send /pending to get every waiting item again with fresh "
        "buttons.")
CONNECTED = ("Connected. Items that wait in your SelfMCP Inbox will arrive here. "
             "Buttons work for 10 minutes; /pending sends fresh ones.")


class OwnerBotError(Exception):
    """Shown to the owner as is: never carries the token."""


def _map(v: Any) -> Mapping[str, Any]:
    return v if isinstance(v, Mapping) else {}


def _str(v: Any) -> str:
    return v if isinstance(v, str) else ""


def _hash(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


class OwnerBot:
    def __init__(self, *, state: StateStore, tokens: TokenStore, sources: Sources,
                 approvals: Callable[[], Any], key: bytes | Callable[[], bytes],
                 public_url: str,
                 calllog: Callable[[], Any] = lambda: None, clock: Clock = system_clock,
                 api_base: str = "",
                 api_factory: Callable[[str], BotApi] | None = None) -> None:
        self.store, self.tokens, self.sources = state, tokens, sources
        self._approvals, self._calllog = approvals, calllog
        # bytes, or a loader called on first use: the worker (uid 10002, ADR 0051 #5) cannot
        # read server.key and never needs it, so nothing reads the key at setup
        self._key_src = key
        self._key_bytes: bytes | None = key if isinstance(key, bytes) else None
        self.public_url = public_url.rstrip("/")
        self.clock = clock
        self._api_factory = api_factory or (lambda t: BotApi(t, base=api_base))
        self._api: BotApi | None = None
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._shown: tuple[str, float] | None = None

    # ---------------------------------------------------------------- helpers
    @property
    def _key(self) -> bytes:
        if self._key_bytes is None:
            assert callable(self._key_src)
            try:
                self._key_bytes = self._key_src()
            except (OSError, RuntimeError) as exc:
                log.error("owner bot: the server key cannot be read (%s); Telegram buttons "
                          "are off in this process", type(exc).__name__, extra={"fields": {
                              "event": "owner_bot_key_unreadable",
                              "error": type(exc).__name__}})
                raise OwnerBotError("The server key cannot be read by this process, so "
                                    "Telegram buttons cannot be signed here.") from None
        return self._key_bytes

    def _now(self) -> float:
        return self.clock.now().timestamp()

    @property
    def state(self) -> BotState:
        return self.store.load()

    async def api(self) -> BotApi | None:
        if self._api is None:
            token = await self.tokens.get()
            if token:
                self._api = self._api_factory(token)
        return self._api

    def link_ok(self) -> bool:
        """Telegram only accepts public https URLs in a button."""
        u = urlsplit(self.public_url)
        return u.scheme == "https" and u.hostname not in ("localhost", "127.0.0.1", "::1")

    def link(self, path: str) -> str:
        return self.public_url + path

    # ---------------------------------------------------------------- owner settings
    async def connect(self, token: str) -> BotState:
        """Check the token with Telegram, keep it in the vault, start a binding code."""
        token = token.strip()
        if not looks_like_token(token):
            raise OwnerBotError("This does not look like a bot token from @BotFather "
                                "(digits, a colon, then letters).")
        api = self._api_factory(token)
        try:
            me = await api.get_me()
        except BotApiError as exc:
            raise OwnerBotError("Telegram did not accept this token: "
                                f"{exc}. Copy it again from @BotFather.") from None
        await self.tokens.put(token)
        self._api = api
        st = BotState(bot_id=int(me["id"]), username=str(me.get("username") or ""),
                      classes=self.state.classes)
        self.store.save(st)
        log.info("owner bot connected", extra={"fields": {"event": "owner_bot_connected"}})
        return st

    def new_code(self) -> str:
        st = self.state
        if not st.connected:
            raise OwnerBotError("Connect a bot first.")
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
        st.code_hash, st.code_exp, st.wrong = _hash(code), self._now() + CODE_TTL_S, {}
        st.chat_id = None
        self.store.save(st)
        self._shown = (code, st.code_exp)  # memory only, for the panel to show
        return code

    def shown_code(self) -> str | None:
        """The binding code while it is live and no chat is bound yet."""
        if self._shown is None or self.state.bound or self._now() >= self._shown[1]:
            return None
        return self._shown[0]

    async def disconnect(self) -> None:
        st = self.state
        api = await self.api()
        if api is not None and st.bound:
            with contextlib.suppress(Exception):
                await api.send(st.chat_id or 0, "SelfMCP disconnected this bot. Buttons "
                                                "here no longer work.")
        with contextlib.suppress(Exception):
            await self.tokens.forget()
        self._api = None
        self.store.save(BotState(classes=st.classes))

    def set_classes(self, table: Mapping[str, str]) -> None:
        st = self.state
        st.classes = {k: v for k, v in table.items() if v in ("telegram", "factor")}
        self.store.save(st)

    async def test(self) -> None:
        st, api = self.state, await self.api()
        if api is None or not st.bound:
            raise OwnerBotError("Bind your chat first.")
        try:
            await api.send(st.chat_id or 0, "SelfMCP test message. Approvals will arrive "
                                            "here.")
        except BotApiError as exc:
            raise OwnerBotError(f"Telegram refused the message: {exc}") from None

    # ---------------------------------------------------------------- buttons
    def _mac(self, op: str, ref: str, exp: str, st: BotState) -> str:
        msg = f"{op}|{ref}|{exp}|{st.chat_id}|{st.bot_id}".encode()
        return b64url(hmac.new(self._key, msg, hashlib.sha256).digest()[:16])

    def _button(self, op: str, ref: str, exp: float, st: BotState) -> str:
        e = format(int(exp), "x")
        return f"{op}|{ref}|{e}|{self._mac(op, ref, e, st)}"  # <= 64 bytes

    def _keyboard(self, item: Item, st: BotState, *, ref: str | None,
                  exp: float) -> list[list[dict[str, str]]]:
        rows: list[list[dict[str, str]]] = []
        if ref is not None and item.kind == "approval" and item.action in BOT_ACTIONS:
            row = []
            if st.telegram_enough(item.action or ""):
                row.append({"text": "Approve", "callback_data":
                            self._button("a", ref, exp, st)})
            row.append({"text": "Reject", "callback_data": self._button("r", ref, exp, st)})
            rows.append(row)
        elif ref is not None and item.kind == "notice":
            rows.append([{"text": "Dismiss", "callback_data":
                          self._button("x", ref, exp, st)}])
        if self.link_ok():
            rows.append([{"text": "Open in panel", "url": self.link(item.open_path)}])
        return rows

    def _text(self, item: Item, st: BotState) -> str:
        text = item.text
        if item.kind == "approval" and item.action and not st.telegram_enough(item.action):
            text += "\nThis needs your passkey or a code: open it in the panel."
        if not self.link_ok():
            text += f"\nPanel: {self.link(item.open_path)}"
        return text

    async def _push(self, api: BotApi, st: BotState, item: Item) -> None:
        ref = secrets.token_urlsafe(9)
        exp = self._now() + BUTTON_TTL_S
        mid = await api.send(st.chat_id or 0, self._text(item, st),
                             self._keyboard(item, st, ref=ref, exp=exp))
        st.refs[ref] = {"item": item.id, "exp": exp}
        st.pushed[item.id] = {"mid": mid, "ref": ref, "exp": exp, "state": "open",
                              "at": self._now()}

    def _save_messages(self, st: BotState) -> None:
        """Save what a scan or ``/pending`` owns (pushed messages, button refs, errors)
        onto the current state: panel changes made while it waited on Telegram (classes,
        a new code, disconnect) are never overwritten; after a rebind they are dropped."""
        fresh = self.state
        if (fresh.bot_id, fresh.chat_id) != (st.bot_id, st.chat_id):
            return
        fresh.pushed, fresh.refs, fresh.used = st.pushed, st.refs, st.used
        fresh.last_error = st.last_error
        self.store.save(fresh)

    # ---------------------------------------------------------------- loop parts
    async def scan_once(self) -> int:
        """Push new Inbox items, close the ones decided elsewhere, retire old buttons."""
        async with self._lock:
            st, api = self.state, await self.api()
            if api is None or not st.bound:
                return 0
            items = await self.sources.pending()
            by_id = {i.id: i for i in items}
            now, sent = self._now(), 0
            try:
                for item in items:
                    if item.id in st.pushed or sent >= MAX_PUSH_PER_SCAN:
                        continue
                    await self._push(api, st, item)
                    sent += 1
                for iid, row in list(st.pushed.items()):
                    if row.get("state") == "deciding":
                        continue
                    if row.get("state") == "closed":
                        if now - float(row.get("at", 0)) > KEEP_CLOSED_S:
                            del st.pushed[iid]
                        continue
                    if iid not in by_id:
                        await api.edit(st.chat_id or 0, int(row["mid"]),
                                       "No longer waiting: decided in the panel, or it "
                                       "expired.")
                        row["state"] = "closed"
                    elif row.get("state") == "open" and float(row.get("exp", 0)) <= now:
                        item = by_id[iid]
                        await api.edit(st.chat_id or 0, int(row["mid"]),
                                       self._text(item, st) + "\nButtons expired: send "
                                       "/pending for fresh ones.",
                                       self._keyboard(item, st, ref=None, exp=0))
                        row["state"] = "stale"
                st.refs = {k: v for k, v in st.refs.items() if float(v["exp"]) > now}
                st.used = {k: v for k, v in st.used.items() if v > now}
                st.last_error = ""
            except BotApiError as exc:
                st.last_error = str(exc)[:200]
            finally:
                self._save_messages(st)
            return sent

    async def poll_once(self, wait_s: int = 0) -> None:
        api = await self.api()
        if api is None or not self.state.connected:
            return
        updates = await api.get_updates(self.state.offset, wait_s=wait_s)
        for upd in updates:
            async with self._lock:
                st = self.state
                uid = upd.get("update_id")
                if isinstance(uid, int) and uid >= st.offset:
                    st.offset = uid + 1
                    self.store.save(st)
            try:
                if isinstance(upd.get("callback_query"), Mapping):
                    await self._on_callback(api, upd["callback_query"])
                elif isinstance(upd.get("message"), Mapping):
                    await self._on_message(api, upd["message"])
            except BotApiError as exc:
                log.warning("owner bot: Telegram call failed", extra={"fields": {
                    "event": "owner_bot_failed", "error": str(exc)[:100]}})

    async def run(self) -> None:
        """Long polling plus the Inbox scan, until cancelled. Survives Telegram outages."""
        async def scans() -> None:
            while True:
                with contextlib.suppress(Exception):
                    await self.scan_once()
                await asyncio.sleep(SCAN_S)

        scanner = asyncio.create_task(scans(), name="owner-bot-scan")
        try:
            while True:
                if not self.state.connected or await self.api() is None:
                    await asyncio.sleep(5)
                    continue
                try:
                    await self.poll_once(wait_s=25)
                except BotApiError as exc:
                    async with self._lock:
                        st = self.state
                        st.last_error = str(exc)[:200]
                        self.store.save(st)
                    await asyncio.sleep(exc.retry_after or 10)
                except Exception:
                    log.warning("owner bot loop error", exc_info=True)
                    await asyncio.sleep(10)
        finally:
            scanner.cancel()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self.run(), name="owner-bot")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    # ---------------------------------------------------------------- updates
    async def _on_message(self, api: BotApi, msg: Mapping[str, Any]) -> None:
        chat = _map(msg.get("chat"))
        sender = _map(msg.get("from"))
        text = _str(msg.get("text"))
        chat_id, from_id = chat.get("id"), sender.get("id")
        if chat.get("type") != "private" or sender.get("is_bot") or chat_id != from_id \
                or not isinstance(chat_id, int):
            return  # groups, channels, bots: never
        st = self.state
        if st.bound:
            if chat_id != st.chat_id:
                return
            if text.strip() == "/pending":
                await self.resend()
            elif text.startswith("/start") or text.startswith("/help"):
                await api.send(chat_id, HELP)
            return
        if not text.startswith("/start ") or not st.code_hash:
            return  # bare /start and anything else: ignored while not bound
        async with self._lock:
            st = self.state
            key = str(from_id)
            if st.wrong.get(key, 0) >= MAX_WRONG:
                return
            good = self._now() < st.code_exp and hmac.compare_digest(
                _hash(text[len("/start "):]), st.code_hash)
            if not good:
                st.wrong[key] = st.wrong.get(key, 0) + 1
                self.store.save(st)
                return
            st.chat_id, st.code_hash, st.code_exp, st.wrong = chat_id, "", 0.0, {}
            st.pushed, st.refs, st.used = {}, {}, {}
            self.store.save(st)
        log.info("owner bot bound", extra={"fields": {"event": "owner_bot_bound"}})
        await api.send(chat_id, CONNECTED)
        await self.scan_once()

    async def resend(self) -> int:
        """``/pending``: every waiting item again, with fresh buttons."""
        async with self._lock:
            st, api = self.state, await self.api()
            if api is None or not st.bound:
                return 0
            for iid, row in list(st.pushed.items()):
                if row.get("state") != "closed":
                    with contextlib.suppress(BotApiError):
                        await api.edit(st.chat_id or 0, int(row["mid"]),
                                       "Sent again below with fresh buttons.")
                    st.refs.pop(str(row.get("ref")), None)
                    del st.pushed[iid]
            self._save_messages(st)
        sent = await self.scan_once()
        if not sent:
            await api.send(self.state.chat_id or 0, "Nothing waits in your Inbox.")
        return sent

    def check_button(self, data: str, st: BotState) -> tuple[str, str] | str:
        """``(op, ref)`` for a valid, live, unused button; otherwise the reason."""
        parts = data.split("|")
        if len(parts) != 4 or parts[0] not in OPS:
            return "invalid"
        op, ref, exp, mac = parts
        if not hmac.compare_digest(mac, self._mac(op, ref, exp, st)):
            return "invalid"
        try:
            expires = int(exp, 16)
        except ValueError:
            return "invalid"
        if self._now() >= expires:
            return "expired"
        if ref in st.used:
            return "used"
        if ref not in st.refs:
            return "expired"
        return op, ref

    async def _on_callback(self, api: BotApi, cq: Mapping[str, Any]) -> None:
        st = self.state
        msg = _map(cq.get("message"))
        chat = _map(msg.get("chat"))
        sender = _map(cq.get("from"))
        cid = str(cq.get("id") or "")
        if not st.bound or chat.get("id") != st.chat_id or sender.get("id") != st.chat_id \
                or sender.get("is_bot"):
            return  # another chat or user: ignored, not even answered
        data = _str(cq.get("data"))
        op = item_id = ""
        async with self._lock:
            st = self.state
            got = self.check_button(data, st)
            if isinstance(got, str):
                reason = got
            else:
                op, ref = got
                item_id = str(st.refs.pop(ref)["item"])
                st.used[ref] = float(int(data.split("|")[2], 16))
                if item_id in st.pushed:  # a scan meanwhile must not edit this message
                    st.pushed[item_id]["state"] = "deciding"
                self.store.save(st)  # single use from here, whatever happens next
                reason = ""
        if reason:
            await api.answer(cid, {
                "used": "Already decided.",
                "expired": "This button expired. Send /pending for fresh ones.",
            }.get(reason, "This button is not valid."))
            return
        mid = msg.get("message_id")
        final = True
        try:
            result = await self.decide(item_id, OPS[op])
            final = bool(result["final"])
            await api.answer(cid, result["short"])
            if isinstance(mid, int):
                await api.edit(st.chat_id or 0, mid, result["text"], result.get("keyboard"))
        finally:
            async with self._lock:
                st = self.state
                row = st.pushed.get(item_id)
                if row is not None:
                    row["state"] = "closed" if final else "stale"
                    row["at"] = self._now()
                    self.store.save(st)

    # ---------------------------------------------------------------- decisions
    async def decide(self, item_id: str, op: str) -> dict[str, Any]:
        st = self.state
        open_kb = ([[{"text": "Open in panel", "url": self.link(f"/i/{item_id}")}]]
                   if self.link_ok() else None)
        if op == "dismiss":
            inbox = self.sources.inbox()
            ok = inbox is not None and await inbox.resolve(item_id, "dismissed",
                                                           via="inbox:telegram")
            await self._log(item_id, "notice", "dismiss", ok)
            return {"short": "Dismissed." if ok else "No longer waiting.",
                    "text": "Dismissed via Telegram." if ok else "No longer waiting.",
                    "final": True}
        found = await self.sources.find(item_id)
        if found is None:
            return {"short": "No longer waiting.", "final": True,
                    "text": "No longer waiting: decided in the panel, or it expired."}
        subject, pending = found
        approve = op == "approve"
        body = render_pending(pending)
        if pending.action not in BOT_ACTIONS or (
                approve and not st.telegram_enough(pending.action)):
            return {"short": "Needs your passkey or a code.", "final": False,
                    "keyboard": open_kb,
                    "text": body + "\nThis needs your passkey or a code: open it in the "
                                   "panel." + ("" if open_kb else
                                               f"\n{self.link(f'/i/{item_id}')}")}
        approvals = self._approvals()
        if approvals is None or not hasattr(approvals, "grant_by_bot"):
            return {"short": "Approvals are not available.", "final": False,
                    "text": body + "\nApprovals are not available on this server."}
        from selfmcp_server.modules.approvals.subjects import SubjectError

        try:
            token = await approvals.grant_by_bot(pending.action, pending.target)
            outcome = await subject.decide(pending, token, approve=approve,
                                           approvals=approvals)
            ok, message, status = outcome.ok, outcome.message, outcome.status
        except (SubjectError, ApprovalError) as exc:
            ok, message, status = False, str(exc) or "It could not be done.", "failed"
        except Exception as exc:
            log.warning("owner bot decision failed", extra={"fields": {
                "event": "owner_bot_decide_failed", "error": type(exc).__name__}})
            ok, message, status = False, "It could not be done; see the panel.", "failed"
        await self._log(item_id, pending.action, op, ok)
        verb = "Approved" if approve else "Rejected"
        if status == "needs_factor":
            return {"short": "Needs your passkey or a code.", "final": False,
                    "keyboard": open_kb, "text": body + "\n" + message}
        mark = ("✅ " if approve else "✖ ") if ok else "⚠ "
        return {"short": f"{verb}." if ok else "Failed.", "final": True,
                "text": f"{body}\n\n{mark}{verb} via Telegram. {message}"}

    async def _log(self, item_id: str, action: str, op: str, ok: bool) -> None:
        verb = {"approve": "Approved", "reject": "Rejected", "dismiss": "Dismissed"}[op]
        log.info("owner bot decision", extra={"fields": {
            "event": "owner_bot_decision", "action": action, "decision": op, "ok": ok}})
        calllog = self._calllog()
        if calllog is None:
            return
        import uuid

        from selfmcp_core.contracts.calllog import CallRecord

        try:
            await calllog.record(CallRecord(
                ts=self.clock.now(), call_id=f"tg-{uuid.uuid4()}",
                client_connection_id=None, client_family="telegram", client_mode="owner",
                protocol_version="", tool=f"{verb} via Telegram: {action}", upstream=None,
                tier="service", via="telegram",
                args_hash=hmac.new(self._key, item_id.encode(), hashlib.sha256).digest(),
                args_size=0, duration_ms=0, status="ok" if ok else "error",
                error_code=None if ok else "telegram_failed",
                draft_id=item_id if item_id[:2] in ("d_", "a_", "r_", "u_") else None,
                principal_id="owner"))
        except Exception:
            log.warning("owner bot: activity log write failed", exc_info=True)

    # ---------------------------------------------------------------- panel view
    def view(self) -> dict[str, Any]:
        st = self.state
        return {"connected": st.connected, "bound": st.bound, "username": st.username,
                "binding": st.connected and not st.bound and bool(st.code_hash)
                and self._now() < st.code_exp,
                "classes": st.table(), "last_error": st.last_error,
                "waiting": sum(1 for r in st.pushed.values() if r.get("state") != "closed")}
