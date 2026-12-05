"""Settings -> Notifications & Telegram (ADR 0102): connect the owner's own bot, bind his
chat with a one-time code, choose per class of action whether a Telegram button is enough.

Connecting a bot, a new binding code and "Telegram is enough" for a class that needed a
passkey or code all give approval power to a new place: each asks for a passkey or a code
first (``permissions.lower``). Disconnecting and asking for more are free."""

from __future__ import annotations

from typing import Any

from fastapi.responses import Response

from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_server.panel.core import Panel, Rq

PAGE = "/panel/telegram"
MESSAGES = ("connected", "code", "saved", "tested", "disconnected", "failed", "bad_token",
            "no_bot")


def add(p: Panel) -> None:
    from selfmcp_server.modules.owner_bot import CLASSES, OwnerBotError, lowers

    def bot(rq: Rq) -> Any:
        return p.d.owner_bot

    def back(key: str) -> str:
        return f"{PAGE}?tg={key}"

    @p.get("/panel/telegram")
    async def page(rq: Rq) -> Response:
        b = bot(rq)
        msg = rq.query("tg")
        view = b.view() if b is not None else None
        code = b.shown_code() if b is not None else None
        subs = list(await p.d.push.subscriptions()) if p.d.push is not None else []
        return p.page(rq, "telegram.html", section="telegram", title_key="telegram.title",
                      subs=subs, push=p.d.push is not None, bot=view, code=code,
                      classes=tuple(CLASSES),
                      start_link=(f"https://t.me/{view['username']}?start={code}"
                                  if view and code and view["username"] else ""),
                      msg=msg if msg in MESSAGES else None,
                      error=p.problems.pop((rq.owner.id_hash, PAGE), None))

    @p.post("/panel/telegram/connect")
    async def connect(rq: Rq) -> Response:
        b = bot(rq)
        if b is None:
            return p.go(back("no_bot"))
        token = rq.field("token").strip()
        if not token:
            return p.go(back("bad_token"))

        async def run(_token: ApprovalToken | None = None) -> str:
            try:
                await b.connect(token)
                b.new_code()
            except OwnerBotError as exc:
                p.problem(rq.owner.id_hash, PAGE, exc)
                return back("failed")
            return back("connected")

        return await p.confirm(rq, "permissions.lower", "telegram", back=PAGE, run=run,
                               summary=p.t("telegram.confirm_connect"))

    @p.post("/panel/telegram/code")
    async def code(rq: Rq) -> Response:
        b = bot(rq)
        if b is None:
            return p.go(back("no_bot"))

        async def run(_token: ApprovalToken | None = None) -> str:
            try:
                b.new_code()
            except OwnerBotError as exc:
                p.problem(rq.owner.id_hash, PAGE, exc)
                return back("failed")
            return back("code")

        return await p.confirm(rq, "permissions.lower", "telegram", back=PAGE, run=run,
                               summary=p.t("telegram.confirm_code"))

    @p.post("/panel/telegram/classes")
    async def classes(rq: Rq) -> Response:
        b = bot(rq)
        if b is None:
            return p.go(back("no_bot"))
        old = b.state.table()
        new = {c: rq.field("cls." + c) for c in CLASSES
               if rq.field("cls." + c) in ("telegram", "factor")}
        new = {**old, **new}

        async def run(_token: ApprovalToken | None = None) -> str:
            b.set_classes(new)
            return back("saved")

        less = lowers(old, new)
        if not less:
            return p.go(await run())
        return await p.confirm(
            rq, "permissions.lower", "telegram", back=PAGE, run=run,
            summary=p.t("telegram.confirm_classes"),
            details=[(p.t("telegram.now_enough"),
                      ", ".join(p.t("telegram.cls_" + c) for c in less))])

    @p.post("/panel/telegram/test")
    async def test(rq: Rq) -> Response:
        b = bot(rq)
        if b is None:
            return p.go(back("no_bot"))
        try:
            await b.test()
        except OwnerBotError as exc:
            p.problem(rq.owner.id_hash, PAGE, exc)
            return p.go(back("failed"))
        return p.go(back("tested"))

    @p.post("/panel/telegram/disconnect")
    async def disconnect(rq: Rq) -> Response:
        b = bot(rq)
        if b is None:
            return p.go(back("no_bot"))
        await b.disconnect()
        return p.go(back("disconnected"))
