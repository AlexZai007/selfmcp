"""Manifest, egress list, settings and the Telethon adapter's offline parts."""

from __future__ import annotations

import ast
import ipaddress
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from selfmcp_tg import adapter as A
from selfmcp_tg import deny, net, settings

pytestmark = [pytest.mark.m2b, pytest.mark.connectors]
HERE = Path(__file__).resolve().parents[1]
MANIFEST = yaml.safe_load((HERE / "selfmcp.connector.yaml").read_text())


def test_manifest_shape() -> None:
    m = MANIFEST
    assert m["id"] == "telegram" and m["instances"] == "single"
    assert m["run"]["mode"] == "service" and m["auth"] == [{"kind": "interactive"}]
    assert m["provides"] == ["notify"] and m["help_hosts"] == ["my.telegram.org"]
    slots = {s["name"]: s for s in m["secrets"]}
    assert slots["api_hash"]["required"] is True
    assert slots["session"]["output"] is True and slots["bot_owner"]["output"] is True
    assert not slots["bot_token"].get("output") and slots["bot_token"]["required"] is False
    assert m["effects"]["read"] == ["chats", "history", "search", "get_media"]
    assert m["effects"]["send"] == ["send", "reply", "forward"]
    assert all(m["tool_hints"][t]["sensitive_output"] for t in m["effects"]["read"])
    assert len(m["supersedes"]) >= 3 and all(len(e) == 1 for e in m["supersedes"])
    assert "first_party" not in str(m) and "trust" not in m


def test_manifest_parses_with_core() -> None:
    mod = pytest.importorskip("selfmcp_core.connectors.manifest")
    parsed = mod.parse_manifest((HERE / "selfmcp.connector.yaml").read_text())
    assert parsed.id == "telegram" and parsed.select_auth({}).kind == "interactive"


def test_egress_is_cidr_only_and_matches_the_code() -> None:
    hosts = MANIFEST["network"]["hosts"]
    assert MANIFEST["network"]["egress"] == "allow"
    assert hosts == list(net.CIDRS)
    for h in hosts:  # CIDRs only: no host names, so no DNS and no proxy
        n = ipaddress.ip_network(h)
        assert n.version == 4 and n.is_global and n.prefixlen >= 20
    assert all(net.in_ranges(a) for a in net.BOT_API_ADDRS)
    assert not net.in_ranges("203.0.113.9") and not net.in_ranges("not-an-address")


def _argv(**config: Any) -> list[str]:
    """The manifest's entrypoint args, filled the way the hub fills them (one item each)."""
    props = MANIFEST["config"]["properties"]
    cfg = {k: p.get("default") for k, p in props.items()} | {"api_id": 12345} | config
    assert all(v is not None for v in cfg.values())  # no template is left without a value
    pattern = re.compile(r"\{config\.([A-Za-z_][A-Za-z0-9_]*)\}")
    return [pattern.sub(lambda m: str(cfg[m.group(1)]), a)
            for a in MANIFEST["entrypoint"]["args"][2:]]


def test_entrypoint_templates_have_defaults_and_parse() -> None:
    argv = _argv(cache_chats="@a, -100,@a")
    s = settings.resolve(settings.parse(argv), env={
        "TG_API_HASH": "h" * 32, "TG_SESSION": " s ", "TG_BOT_TOKEN": "7:x",
        "TG_BOT_OWNER_ID": "42"})
    assert (s.api_id, s.cache_chats, s.events_from) == (12345, ("@a", "-100"), "private")
    assert (s.session, s.bot_owner_id, s.adapter) == ("s", 42, "telethon")
    assert s.watch is True and str(s.state_dir) == "/var/lib/connector"
    assert "h" * 32 not in repr(s) and "7:x" not in repr(s)
    env_names = {x["env"] for x in MANIFEST["secrets"]}
    assert env_names == {"TG_API_HASH", "TG_SESSION", "TG_BOT_TOKEN", "TG_BOT_OWNER_ID"}


@pytest.mark.parametrize(("raw", "want"), [
    ("-1001,-1002", ("-1001", "-1002")),  # group and channel ids are negative
    ("-100,@a", ("-100", "@a")), ("-5", ("-5",)), ("", ()), ("--help", ("--help",)),
    ("@a b, -7", ("@a b", "-7")),
])
def test_config_values_never_read_as_options(raw: str, want: tuple[str, ...]) -> None:
    """Every flag and its value are one argv item, so a value starting with ``-`` is safe."""
    args = MANIFEST["entrypoint"]["args"]
    assert all("{config." not in a or (a.startswith("--") and "=" in a) for a in args)
    s = settings.resolve(settings.parse(_argv(cache_chats=raw)), env={})
    assert s.cache_chats == want and s.api_id == 12345


def test_unreadable_command_line_is_an_error_not_an_exit() -> None:
    """The process must stay up to serve ``__health``/``__setup`` (no restart loop)."""
    for argv in (["--cache-chats", "-1001,-1002"], ["--api-id=abc"], ["--nope"]):
        with pytest.raises(settings.SettingsError):
            settings.parse(argv)


@pytest.mark.parametrize(("argv", "env"), [
    (["--events-from", "everyone"], {}), (["--adapter", "fake"], {}),
    (["--adapter", "other"], {}), ([], {"TG_BOT_OWNER_ID": "abc"}),
    (["--bot-api-base", "https://bot.example.org"], {}),
    (["--cache-chats", ",".join(f"@c{i}" for i in range(60))], {}),
])
def test_bad_settings_are_refused(argv: list[str], env: dict[str, str]) -> None:
    with pytest.raises(settings.SettingsError):
        settings.resolve(settings.parse(argv), env=env)


def test_deny_list() -> None:
    assert deny.bot_id_of("7000001:abc") == 7000001
    assert deny.bot_id_of("") is None and deny.bot_id_of("abc") is None
    d = deny.DenyList([7])
    msg = A.Message(id=1, chat_id=5, chat_title="c", sender_id=7, sender_name="b", text="t",
                    date=0)
    assert d.hides(msg) and d.messages([msg]) == [] and not deny.DenyList()
    with pytest.raises(deny.Denied) as exc:
        d.check_chat(7)
    assert "7" not in str(exc.value)


def test_account_label_masks_the_phone() -> None:
    assert A.Account(1, "N", username="u").label == "@u"
    assert A.Account(1, "N", phone="15550100001").label == "+1******0001"
    assert A.Account(1, "N").label == "N"


def test_imports_allowed() -> None:
    """Only the SDK, ``mcp`` and Telethon; Telethon only behind the adapter (ARCH §4.15)."""
    allowed = set(sys.stdlib_module_names) | {"selfmcp_tg", "selfmcp_connector_sdk", "mcp"}
    for py in (HERE / "src").rglob("*.py"):
        tree = ast.parse(py.read_text())
        mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)
                for a in n.names}
        mods |= {n.module.split(".")[0] for n in ast.walk(tree)
                 if isinstance(n, ast.ImportFrom) and n.module and n.level == 0}
        extra = mods - allowed
        assert extra <= ({"telethon"} if py.name == "telethon_adapter.py" else set()), py


def test_pack_settings_cover_the_lock() -> None:
    """ADR 0038 #12: every dependency without a wheel is named for a source build, and the
    memory limit matches what was measured with Telethon shipped as bytecode."""
    import tomllib

    pack = tomllib.loads((HERE / "pyproject.toml").read_text())["tool"]["selfmcp"]["pack"]
    lock = tomllib.loads((HERE / "uv.lock").read_text())
    no_wheel = {p["name"] for p in lock["package"]
                if "registry" in p.get("source", {}) and not p.get("wheels")}
    assert no_wheel == set(pack["sdist"]) == {"pyaes"}
    assert pack["precompile"] == ["telethon"]
    assert MANIFEST["run"]["limits"] == {"memory_mb": 160, "cpus": 0.25, "pids": 64}


def test_readme_is_short() -> None:
    assert len((HERE / "README.md").read_text().splitlines()) <= 30


# ---- Telethon adapter, offline (skipped where Telethon is not installed; the connector's
# own environment has it: `uv run --project connectors/telegram pytest ...`)

async def test_telethon_state_round_trip_and_errors() -> None:
    pytest.importorskip("telethon")
    from selfmcp_tg import telethon_adapter as T
    from telethon import errors
    from telethon import types as tl

    ad = T.TelethonAdapter(12345, "0" * 32, "")
    client = ad._client()
    assert client.parse_mode is None and client.flood_sleep_threshold == 0
    assert ad.export_session() == "" and ad.dc_address() is None
    st: dict[str, Any] = {"pts": 10, "qts": 0, "seq": 3, "date": 1_700_000_000,
                          "channels": {"555": {"pts": 7, "hash": 999}}}
    assert T.load_box(client, st) is True
    assert ad.export_state() == st  # counters survive a restart through the volume
    assert "key" not in str(ad.export_state())
    for bad in ({}, {"pts": 0, "date": 1}, {"pts": "x", "date": 1},
                {"pts": 1, "date": 1, "channels": {"a": {}}}):
        assert T.load_box(client, bad) is False

    def err(cls: Any, **kw: Any) -> Exception:
        return T.translate(cls(request=None, **kw))

    flood = err(errors.FloodWaitError, capture=42)
    assert isinstance(flood, A.FloodWait) and flood.seconds == 42
    assert isinstance(err(errors.SessionPasswordNeededError), A.PasswordNeeded)
    assert isinstance(err(errors.PhoneCodeInvalidError), A.CodeInvalid)
    assert isinstance(err(errors.PhoneCodeExpiredError), A.CodeExpired)
    assert isinstance(err(errors.PasswordHashInvalidError), A.PasswordInvalid)
    assert isinstance(err(errors.PhoneNumberInvalidError), A.PhoneInvalid)
    assert isinstance(err(errors.AuthKeyUnregisteredError), A.NotAuthorized)
    assert isinstance(err(errors.UsernameNotOccupiedError), A.NotFound)
    assert isinstance(T.translate(ValueError("no entity")), A.NotFound)
    other = err(errors.ChatWriteForbiddenError)
    assert type(other) is A.AdapterError and "ChatWriteForbidden" in str(other)

    user = tl.User(id=5, first_name="Fixture", bot=True, username="fx_bot")
    assert T.chat_kind(user) == "bot" and T.to_account(user).label == "@fx_bot"
    assert T.chat_kind(tl.Chat(id=1, title="g", photo=None, participants_count=1,
                               date=None, version=1)) == "group"
