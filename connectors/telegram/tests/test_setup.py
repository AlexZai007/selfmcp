"""``__setup``: phone -> code -> 2FA -> session output; bot one-time-code binding."""

from __future__ import annotations

import logging
import re
from typing import Any

import pytest
from mcp import Client
from selfmcp_tg import fake, setup_flow

from selfmcp_connector_sdk import log as sdk_log

pytestmark = [pytest.mark.m2b, pytest.mark.connectors]
PHONE = "+15550100001"
OWNER, ALICE, SESSION = 4242, 2001, "fxtg_test-session-0123456789"
# core refuses a step that uses these words (ARCH §4.6 block list)
BLOCKED = ("selfmcp", "vault", "master password", "recovery", "passkey", "server password",
           "hub password", "owner password")
_STEP_ID = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


async def raw(c: Any, name: str, args: dict[str, Any] | None = None) -> Any:
    r = await c.call_tool(name, args or {})
    assert not r.is_error, r.content
    return r.structured_content


async def step(c: Any, sid: str, step_id: str | None = None, **answers: Any) -> dict[str, Any]:
    res = await raw(c, "__setup", {"session": sid, "step": step_id, "answers": answers})
    if res["status"] == "need_input":
        st = res["step"]
        assert _STEP_ID.match(st["id"]) and st["title"]
        assert st["schema"]["type"] == "object" and isinstance(st["schema"]["properties"], dict)
        texts = [st["title"], st["message"]] + [
            str(p.get(k, "")) for p in st["schema"]["properties"].values()
            for k in ("title", "description")]
        assert not any(b in t.lower() for t in texts for b in BLOCKED), texts
    return res


async def test_login_phone_code_done(make: Any, world: fake.FakeWorld) -> None:
    async with Client(make(session="")) as c:
        assert (await raw(c, "__health"))["status"] == "starting"
        r = await step(c, "st_1")
        assert r["step"]["id"] == "phone" and r["step"]["sensitive"] is False
        r = await step(c, "st_1", "phone", phone=PHONE)
        assert r["step"]["id"] == "code" and r["step"]["sensitive"] is True
        r = await step(c, "st_1", "code", code="11111")
        assert r["step"]["id"] == "code" and "Wrong code" in r["step"]["message"]
        r = await step(c, "st_1", "code", code=24680)  # a form may post a number
        assert r["status"] == "done" and r["account_label"] == "@fixture_owner"
        session = r["secret_outputs"]["session"]
        assert set(r["secret_outputs"]) == {"session"} and world.session_ok(session)


async def test_login_with_cloud_password(make: Any, world: fake.FakeWorld) -> None:
    world.password = fake.PASSWORD
    async with Client(make(session="")) as c:
        await step(c, "st_1")
        await step(c, "st_1", "phone", phone="+1 555 010-0001")
        r = await step(c, "st_1", "code", code=fake.CODE)
        assert r["step"]["id"] == "password" and r["step"]["sensitive"] is True
        assert r["step"]["schema"]["properties"]["password"]["format"] == "password"
        r = await step(c, "st_1", "password", password="nope")
        assert r["step"]["id"] == "password" and "Wrong password" in r["step"]["message"]
        r = await step(c, "st_1", "password", password=fake.PASSWORD)
        assert r["status"] == "done" and world.session_ok(r["secret_outputs"]["session"])


async def test_flood_wait_bad_phone_and_restart(make: Any, world: fake.FakeWorld) -> None:
    async with Client(make(session="")) as c:
        await step(c, "st_1")
        r = await step(c, "st_1", "phone", phone=fake.FLOOD_PHONE)
        assert r["step"]["id"] == "phone" and r["retry_after_s"] == fake.FLOOD_WAIT_S
        r = await step(c, "st_1", "phone", phone="+4915550100001")
        assert r["step"]["id"] == "phone" and "does not know" in r["step"]["message"]
        r = await step(c, "st_1", "phone", phone="12345")
        assert r["step"]["id"] == "phone" and r["retry_after_s"] is None
        await step(c, "st_1", "phone", phone=PHONE)
        for _ in range(setup_flow.MAX_TRIES - 1):
            assert (await step(c, "st_1", "code", code="00000"))["status"] == "need_input"
        r = await step(c, "st_1", "code", code="00000")
        assert r == {"status": "error", "message": "Too many wrong codes. Start again.",
                     "restart": True}
        # the flow is gone: an answer to an old step restarts, never continues
        r = await step(c, "st_1", "code", code=fake.CODE)
        assert r["status"] == "error" and r["restart"] is True
        assert not world.sessions - {SESSION}


async def test_expired_code_and_out_of_order_steps(make: Any, world: fake.FakeWorld) -> None:
    async with Client(make(session="")) as c:
        r = await step(c, "st_9", "code", code=fake.CODE)  # no flow at all
        assert r["status"] == "error" and r["restart"] is True
        await step(c, "st_1")
        r = await step(c, "st_1", "password", password=fake.PASSWORD)  # skipping the code
        assert r["status"] == "error" and r["restart"] is True
        await step(c, "st_1")
        await step(c, "st_1", "phone", phone=PHONE)
        world.code_expired = True
        r = await step(c, "st_1", "code", code=fake.CODE)
        assert r["status"] == "error" and "expired" in r["message"] and r["restart"] is True
        r = await raw(c, "__setup", {"session": "", "step": None, "answers": {}})
        assert r["status"] == "error"


async def test_missing_api_credentials(world: fake.FakeWorld, tmp_path: Any) -> None:
    from selfmcp_tg.server import build_server
    from selfmcp_tg.settings import Settings

    s = Settings(api_id=0, state_dir=tmp_path, adapter="fake")
    async with Client(build_server(s, fake.factory(world))) as c:
        r = await step(c, "st_1")
        assert r["status"] == "error" and "API ID" in r["message"]
    async with Client(build_server(None, None, error="bad events_from")) as c:
        r = await step(c, "st_1")
        assert r["status"] == "error" and "bad events_from" in r["message"]
        assert (await raw(c, "__health"))["status"] == "error"


async def test_answers_and_session_never_logged(make: Any, world: fake.FakeWorld,
                                                caplog: pytest.LogCaptureFixture) -> None:
    world.password = fake.PASSWORD
    caplog.set_level(logging.DEBUG)
    async with Client(make(session="")) as c:
        await step(c, "st_1")
        await step(c, "st_1", "phone", phone=PHONE)
        await step(c, "st_1", "code", code=fake.CODE)
        r = await step(c, "st_1", "password", password=fake.PASSWORD)
    session = r["secret_outputs"]["session"]
    for secret in (fake.CODE, fake.PASSWORD, session):
        assert secret not in caplog.text
        assert sdk_log.redact(f"x {secret} y") == "x [redacted] y"


# ---------------------------------------------------------------- bot binding (#25)

def code_of(res: dict[str, Any]) -> str:
    m = re.search(r"/start ([A-Z2-9]{4}-[A-Z2-9]{4})", res["step"]["message"])
    assert m, res
    return m.group(1)


async def test_bot_bound_by_one_time_code(make: Any, world: fake.FakeWorld,
                                          botapi: Any) -> None:
    botapi.user_says(OWNER, "/start")  # sent before the code existed: dropped unread
    async with Client(make(session="", bot=botapi)) as c:
        await step(c, "st_1")
        await step(c, "st_1", "phone", phone=PHONE)
        r = await step(c, "st_1", "code", code=fake.CODE)
        assert r["step"]["id"] == "bot_bind" and "@fixture_notify_bot" in r["step"]["message"]
        assert r["step"]["sensitive"] is False
        code = code_of(r)
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SENT)
        assert r["step"]["id"] == "bot_bind" and "No message" in r["step"]["message"]
        assert code_of(r) == code
        botapi.user_says(OWNER, f"/start {code.lower()}")  # case and dash do not matter
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SENT)
        assert r["status"] == "done", r
        assert r["secret_outputs"]["bot_owner"] == str(OWNER)
        assert world.session_ok(r["secret_outputs"]["session"])
        assert [m["chat_id"] for m in botapi.sent] == [OWNER]  # one confirmation, to the owner
        assert botapi.updates == []  # read updates were confirmed


@pytest.mark.parametrize("attempt", [
    {"text": "/start"}, {"text": "/start "}, {"text": "/start WRONG-CODE"},
    {"text": "hello {code}"}, {"text": "/start {code} extra"}, {"text": "/startx {code}"},
    {"text": "/start {code}", "chat_type": "group", "chat_id": -77},
    {"text": "/start {code}", "is_bot": True},
])
async def test_start_without_valid_code_is_ignored(make: Any, botapi: Any, monkeypatch: Any,
                                                   attempt: dict[str, Any]) -> None:
    monkeypatch.setattr(setup_flow, "BIND_POLL_GAP_S", 0.0)
    async with Client(make(session="", bot=botapi)) as c:
        await step(c, "st_1")
        await step(c, "st_1", "phone", phone=PHONE)
        code = code_of(await step(c, "st_1", "code", code=fake.CODE))
        kw = dict(attempt)
        botapi.user_says(ALICE, kw.pop("text").format(code=code), **kw)
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SENT)
        assert r["status"] == "need_input" and r["step"]["id"] == "bot_bind"
        assert botapi.sent == []  # the bot stays silent: no reply, nothing bound
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SKIP)
        assert r["status"] == "done" and "bot_owner" not in r["secret_outputs"]


async def test_bind_code_expires_and_wrong_codes_count_per_sender(
        make: Any, botapi: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(setup_flow, "BIND_POLL_GAP_S", 0.0)
    srv = make(session="", bot=botapi)
    now = [1000.0]
    srv.flows.clock = lambda: now[0]
    async with Client(srv) as c:
        await step(c, "st_1")
        await step(c, "st_1", "phone", phone=PHONE)
        first = code_of(await step(c, "st_1", "code", code=fake.CODE))
        now[0] += setup_flow.BIND_TTL_S + 1
        botapi.user_says(OWNER, f"/start {first}")  # right code, 10 minutes too late
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SENT)
        second = code_of(r)
        assert r["status"] == "need_input" and second != first and "expired" in r["step"]["message"]
        # A stranger hammering the bot neither voids the owner's code nor gets more than
        # BIND_MAX_WRONG guesses: after that even the right code from them is ignored.
        for _ in range(setup_flow.BIND_MAX_WRONG * 3):
            botapi.user_says(ALICE, "/start AAAA-AAAA")
        botapi.user_says(ALICE, f"/start {second}")
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SENT)
        assert r["status"] == "need_input" and code_of(r) == second
        assert "Too many" not in r["step"]["message"] and botapi.sent == []
        botapi.user_says(OWNER, "/start BBBB-BBBB")  # the owner's own typo is only theirs
        botapi.user_says(OWNER, f"/start {second}")
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SENT)
        assert r["status"] == "done" and r["secret_outputs"]["bot_owner"] == str(OWNER)
        assert [m["chat_id"] for m in botapi.sent] == [OWNER]


async def test_many_senders_with_wrong_codes_rotate_the_code(make: Any, botapi: Any,
                                                             monkeypatch: Any) -> None:
    """The last resort: wrong codes from many accounts together bound the guesses (and
    the memory) one code can absorb."""
    monkeypatch.setattr(setup_flow, "BIND_POLL_GAP_S", 0.0)
    monkeypatch.setattr(setup_flow, "BIND_MAX_WRONG_TOTAL", 6)
    async with Client(make(session="", bot=botapi)) as c:
        await step(c, "st_1")
        await step(c, "st_1", "phone", phone=PHONE)
        first = code_of(await step(c, "st_1", "code", code=fake.CODE))
        for sender in range(6):
            botapi.user_says(900_000 + sender, "/start AAAA-AAAA")
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SENT)
        second = code_of(r)
        assert second != first and "Too many wrong codes" in r["step"]["message"]
        botapi.user_says(OWNER, f"/start {first}")  # the rotated-out code is dead
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SENT)
        assert r["status"] == "need_input"
        botapi.user_says(OWNER, f"/start {second}")  # and the counters started afresh
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SENT)
        assert r["status"] == "done" and r["secret_outputs"]["bot_owner"] == str(OWNER)


async def test_rebind_only_when_already_logged_in(make: Any, botapi: Any) -> None:
    """A valid session + a new bot token: setup goes straight to binding, no new login."""
    async with Client(make(bot=botapi)) as c:
        r = await step(c, "st_1")
        assert r["step"]["id"] == "bot_bind"
        botapi.user_says(OWNER, f"/start {code_of(r)}")
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SENT)
        assert r == {"status": "done", "account_label": "@fixture_owner",
                     "secret_outputs": {"bot_owner": str(OWNER)}}
    async with Client(make(bot=botapi, bot_owner=OWNER)) as c:  # bound: nothing to ask
        r = await step(c, "st_2")
        assert r == {"status": "done", "account_label": "@fixture_owner", "secret_outputs": {}}
    async with Client(make(session="fxtg_revoked", bot=botapi, bot_owner=OWNER)) as c:
        assert (await step(c, "st_3"))["step"]["id"] == "phone"  # dead session: log in again


async def test_bad_bot_token_can_be_skipped(make: Any, botapi: Any) -> None:
    botapi.token = "1:other"  # the API now answers 401 to the configured token
    async with Client(make(session="", bot=botapi)) as c:
        botapi.token = "2:changed"
        await step(c, "st_1")
        await step(c, "st_1", "phone", phone=PHONE)
        r = await step(c, "st_1", "code", code=fake.CODE)
        assert r["step"]["id"] == "bot_bind" and "did not accept" in r["step"]["message"]
        r = await step(c, "st_1", "bot_bind", action=setup_flow.SKIP)
        assert r["status"] == "done" and set(r["secret_outputs"]) == {"session"}
