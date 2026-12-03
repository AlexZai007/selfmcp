"""``__notify``: the optional bot as a notify sink, against the fake Bot API."""

from __future__ import annotations

from typing import Any

import pytest
from mcp import Client
from selfmcp_tg import botapi as botapi_mod

pytestmark = [pytest.mark.m2b, pytest.mark.connectors]
OWNER = 4242
LINK = "https://hub.example.test/i/01HZX"


async def test_notify_sends_title_and_link_button(make: Any, botapi: Any, h: Any) -> None:
    async with Client(make(bot=botapi, bot_owner=OWNER)) as c:
        assert (await h.call(c, "__health"))["bot"] == "bound"
        r = await h.call(c, "__notify", {"title": "New draft to approve", "deep_link": LINK})
        assert r == {"ok": True}
        (msg,) = botapi.sent
        assert msg["chat_id"] == OWNER and msg["text"] == "New draft to approve"
        assert msg["reply_markup"] == {"inline_keyboard": [[{"text": "Open", "url": LINK}]]}
        assert "parse_mode" not in msg  # plain text: nothing in a preview becomes markup
        assert msg["link_preview_options"] == {"is_disabled": True}


async def test_preview_only_when_core_passes_one(make: Any, botapi: Any, h: Any) -> None:
    async with Client(make(bot=botapi, bot_owner=OWNER)) as c:
        await h.call(c, "__notify", {"title": "New draft\nto approve", "deep_link": LINK,
                                     "preview": "To Alice: see you at noon"})
        await h.call(c, "__notify", {"title": "Vault locked", "deep_link": LINK})
    assert botapi.sent[0]["text"] == "New draft to approve\n\nTo Alice: see you at noon"
    assert botapi.sent[1]["text"] == "Vault locked"


async def test_unbound_or_missing_bot_does_not_confirm(make: Any, botapi: Any, h: Any) -> None:
    args = {"title": "New draft to approve", "deep_link": LINK}
    async with Client(make(bot=botapi)) as c:  # token set, nobody bound yet
        assert (await h.call(c, "__health"))["bot"] == "unbound"
        assert (await h.call(c, "__notify", args))["ok"] is False
    async with Client(make()) as c:
        assert (await h.call(c, "__health"))["bot"] == "off"
        assert (await h.call(c, "__notify", args))["ok"] is False
    assert botapi.sent == []


@pytest.mark.parametrize("link", ["javascript:alert(1)", "tg://resolve?domain=x", "",
                                  "https://hub.example.test/i/a b", "https://x/" + "a" * 600,
                                  "http://hub.example.test/i/01HZX", "https://", "http://",
                                  "http://127.0.0.1.example.test/i/1",
                                  "https://u:p@hub.example.test/i/1"])
async def test_bad_links_are_not_sent(make: Any, botapi: Any, h: Any, link: str) -> None:
    async with Client(make(bot=botapi, bot_owner=OWNER)) as c:
        r = await h.call(c, "__notify", {"title": "New draft to approve", "deep_link": link})
        assert r["ok"] is False and botapi.sent == []


async def test_button_refused_falls_back_to_text_link(make: Any, botapi: Any, h: Any) -> None:
    botapi.reject_buttons = True
    link = "http://127.0.0.1:8080/i/01HZX"  # local mode: the Bot API refuses such buttons
    async with Client(make(bot=botapi, bot_owner=OWNER)) as c:
        r = await h.call(c, "__notify", {"title": "New draft to approve", "deep_link": link})
    assert r == {"ok": True}
    assert botapi.sent == [{"chat_id": OWNER, "text": f"New draft to approve\n\n{link}",
                            "link_preview_options": {"is_disabled": True}}]


async def test_api_failure_is_reported_without_the_token(make: Any, botapi: Any, h: Any) -> None:
    async with Client(make(bot=botapi, bot_owner=OWNER)) as c:
        botapi.fail_with = {"ok": False, "error_code": 429, "description": "Too Many Requests",
                            "parameters": {"retry_after": 7}}
        r = await h.call(c, "__notify", {"title": "t", "deep_link": LINK})
        assert r == {"ok": False, "reason": "rate limited"}
        botapi.fail_with = {"ok": False, "error_code": 403, "description": "Forbidden"}
        r = await h.call(c, "__notify", {"title": "t", "deep_link": LINK})
        assert r == {"ok": False, "reason": "bot API error 403"}
        botapi.stop()  # nothing listens any more
        r = await h.call(c, "__notify", {"title": "t", "deep_link": LINK})
        assert r["ok"] is False and botapi.token not in str(r)


def test_bot_api_base_is_real_api_or_loopback() -> None:
    assert botapi_mod.check_base("") == ""
    assert botapi_mod.check_base("http://127.0.0.1:8081/") == "http://127.0.0.1:8081"
    for bad in ("https://api.example.org", "http://198.51.100.7:80", "http://127.0.0.1",
                "http://127.0.0.1:80/x", "http://u@127.0.0.1:80", "file:///etc/passwd"):
        with pytest.raises(ValueError, match=r"loopback|127"):
            botapi_mod.check_base(bad)
    real = botapi_mod.BotApi("1:x")._connections(1.0)
    assert [c.host for c in real] == ["api.telegram.org"]  # SNI + certificate name
    assert [c._address for c in real] == list(botapi_mod.net.BOT_API_ADDRS)  # type: ignore[attr-defined]


async def test_health_shows_a_bot_that_does_not_answer(make: Any, botapi: Any, h: Any) -> None:
    """A wrong token or an unreachable Bot API address must not look like ``bound``."""
    botapi.fail_with = {"ok": False, "error_code": 401, "description": "Unauthorized"}
    srv = make(bot=botapi, bot_owner=OWNER)
    async with Client(srv) as c:
        health = await h.call(c, "__health")
        assert health["bot"] == "failing" and health["bot_error"] == "bot API error 401"
        assert botapi.token not in str(health)
        botapi.fail_with = None
        assert (await h.call(c, "__health"))["bot"] == "failing"  # probed every few minutes
        srv.tg._bot_probed = None
        health = await h.call(c, "__health")
        assert health["bot"] == "bound" and "bot_error" not in health
        botapi.fail_with = {"ok": False, "error_code": 403, "description": "Forbidden"}
        await h.call(c, "__notify", {"title": "t", "deep_link": LINK})
        assert (await h.call(c, "__health"))["bot_error"] == "bot API error 403"  # last failure
        botapi.fail_with = None
        assert (await h.call(c, "__notify", {"title": "t", "deep_link": LINK})) == {"ok": True}
        assert (await h.call(c, "__health"))["bot"] == "bound"
        botapi.stop()
        srv.tg._bot_probed = None
        assert (await h.call(c, "__health"))["bot_error"] == "bot API unreachable"
