"""Settings: non-secret config from argv (``{config.x}`` templates), secrets from env."""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from selfmcp_tg import botapi

EVENT_SCOPES = ("private", "groups", "all")
CACHE_CHATS_MAX = 50


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str = field(default="", repr=False)
    session: str = field(default="", repr=False)
    bot_token: str = field(default="", repr=False)
    bot_owner_id: int | None = None
    cache_chats: tuple[str, ...] = ()
    cache_backfill: int = 500
    events_from: str = "private"
    state_dir: Path = Path("/var/lib/connector")
    adapter: str = "telethon"
    fake_data: Path | None = None
    bot_api_base: str = ""
    watch: bool = True

    def secrets(self) -> tuple[str, ...]:
        return tuple(s for s in (self.api_hash, self.session, self.bot_token) if s)


def split_chats(raw: str) -> tuple[str, ...]:
    items = [x.strip() for x in raw.replace("\n", ",").split(",")]
    out = tuple(dict.fromkeys(x for x in items if x))
    if len(out) > CACHE_CHATS_MAX:
        raise SettingsError(f"at most {CACHE_CHATS_MAX} chats can be cached")
    return out


def resolve(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    if args.events_from not in EVENT_SCOPES:
        raise SettingsError(f"events_from must be one of {', '.join(EVENT_SCOPES)}")
    if args.adapter not in ("telethon", "fake"):
        raise SettingsError("unknown adapter")
    if args.adapter == "fake" and not args.fake_data:
        raise SettingsError("the fake adapter needs --fake-data")
    owner = env.get("TG_BOT_OWNER_ID", "").strip()
    if owner and not owner.isdigit():
        raise SettingsError("the stored notification chat is not a user id")
    try:
        base = botapi.check_base(args.bot_api_base)
    except ValueError as exc:
        raise SettingsError(str(exc)) from None
    return Settings(
        api_id=max(0, int(args.api_id)), api_hash=env.get("TG_API_HASH", "").strip(),
        session=env.get("TG_SESSION", "").strip(), bot_token=env.get("TG_BOT_TOKEN", "").strip(),
        bot_owner_id=int(owner) if owner else None, cache_chats=split_chats(args.cache_chats),
        cache_backfill=max(0, min(int(args.cache_backfill), 5000)),
        events_from=args.events_from, state_dir=Path(args.state_dir), adapter=args.adapter,
        fake_data=Path(args.fake_data) if args.fake_data else None, bot_api_base=base,
        watch=not args.no_watch)


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    """argparse exits the process on a bad command line; a connector must keep serving
    ``__health`` and ``__setup`` instead, so this turns the exit into ``SettingsError``."""
    try:
        return parser().parse_args(argv)
    except SystemExit as exc:
        if exc.code in (0, None):
            raise  # --help
        raise SettingsError("the connector was started with settings it cannot read") from None


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="selfmcp_tg")
    p.add_argument("--api-id", type=int, default=0)
    p.add_argument("--cache-chats", default="")
    p.add_argument("--cache-backfill", type=int, default=500)
    p.add_argument("--events-from", default="private")
    p.add_argument("--state-dir", default="/var/lib/connector")
    p.add_argument("--no-watch", action="store_true")
    # test doubles; the shipped manifest never passes these
    p.add_argument("--adapter", default="telethon")
    p.add_argument("--fake-data", default="")
    p.add_argument("--bot-api-base", default="")
    return p
