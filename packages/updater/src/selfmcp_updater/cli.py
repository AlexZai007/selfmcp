"""``selfmcp-updater`` commands (ADR 0076). Every command prints one JSON object.

    serve                      daemon (daily check, planned apply) + API for the panel
    init --release F --signature F --key F [--channel stable|alpha]
                               trust a key and record the installed release (verified)
    init --running --key F [--channel stable|alpha]
                               adopt a stack that runs no release yet (a build from
                               source): record what runs now as seq 0, so the first
                               published release arrives as a normal, guarded update
                               with snapshot, health gate and rollback (ADR 0106)
    status                     the state file
    check                      check now; applies only when the window says so
    apply-now                  check now and apply without waiting for the window or a
                               hold (the 72 h stable lag still holds)
    hold on|off                the panel's hold button
    resume                     after a failed rollback (maintenance stays on until then)
    unmark SEQ                 let a release marked bad (or counted) be tried again
    self-update                pin the installed release's updater image in .env; the
                               owner then runs `docker compose up -d updater` on the host
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from selfmcp_core.contracts.releases import (
    InstalledRelease,
    KeyRing,
    ReleaseError,
    check_signed,
    parse_public_key,
)
from selfmcp_updater.driver import NotInitialised
from selfmcp_updater.minisign import Ed25519Verifier
from selfmcp_updater.service import UpdaterSettings, build_updater
from selfmcp_updater.store import Busy


def _print(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, indent=1, sort_keys=True, default=str) + "\n")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="selfmcp-updater", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    i = sub.add_parser("init")
    i.add_argument("--release", type=Path)
    i.add_argument("--signature", type=Path)
    i.add_argument("--running", action="store_true")
    i.add_argument("--key", required=True, type=Path)
    i.add_argument("--channel", choices=("stable", "alpha"), default="stable")
    for name in ("status", "check", "apply-now", "resume", "self-update"):
        sub.add_parser(name)
    h = sub.add_parser("hold")
    h.add_argument("value", choices=("on", "off"))
    u = sub.add_parser("unmark")
    u.add_argument("seq", type=int)
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    from selfmcp_core.logging import configure_logging

    configure_logging("INFO", True)
    s = UpdaterSettings.from_env()
    if args.cmd == "serve":
        return _serve(s)
    up, store, stack = build_updater(s)
    try:
        if args.cmd == "status":
            _print(up.state.to_json())
            return 0
        with store.lock():
            if args.cmd == "init" and args.running:
                return _adopt_running(up, stack, args)
            if args.cmd == "init":
                if args.release is None or args.signature is None:
                    _print({"error": "give --release and --signature, or --running"})
                    return 1
                key_text = args.key.read_text("utf-8")
                try:
                    rel = check_signed(args.release.read_bytes(),
                                       args.signature.read_text("utf-8"),
                                       KeyRing(parse_public_key(key_text)), Ed25519Verifier())
                except ReleaseError as exc:
                    _print({"error": "bad_release", "message": str(exc)})
                    return 1
                st = up.initialise(InstalledRelease(
                    version=rel.version, seq=rel.seq, migration_head=rel.migration_head,
                    images=dict(rel.images), channel=args.channel), key_text,
                    expires_at=rel.expires_at)
                _print(st.to_json())
                return 0
            if args.cmd == "hold":
                _print(up.hold(args.value == "on").to_json())
                return 0
            if args.cmd == "unmark":
                _print(up.unmark(args.seq).to_json())
                return 0
            if args.cmd == "self-update":
                ref = up.state.installed.images.get("updater")
                if not ref:
                    _print({"error": "no updater image in the installed release"})
                    return 1
                stack.pin_self(ref)
                _print({"pinned": ref, "next": "run `docker compose up -d updater` in the "
                        "stack folder on the server"})
                return 0
            if args.cmd == "resume":
                out = asyncio.run(up.resume())
            else:
                out = asyncio.run(up.check(manual=args.cmd == "apply-now"))
    except Busy as exc:
        _print({"error": "busy", "message": str(exc)})
        return 3
    except NotInitialised as exc:
        _print({"error": "not_initialised", "message": str(exc)})
        return 2
    _print(out.to_json())
    return 0 if out.outcome in ("done", "up_to_date", "waiting") else 1


RUNNING_DEFAULTS = {"app": "selfmcp-app:dev", "vaultd": "selfmcp-vaultd:dev",
                    "updater": "selfmcp-updater:dev"}


def _adopt_running(up: Any, stack: Any, args: argparse.Namespace) -> int:
    """What the stack runs now becomes installed seq 0: its .env image pins (compose
    defaults where none is pinned) and the database's current revision."""
    from selfmcp_updater.compose import COMPONENT_ENV

    if up.store.load() is not None:
        _print({"error": "already initialised", "message": "the updater has a state"})
        return 1
    env = stack.c.read_env()
    images = {comp: env[var] for comp, var in COMPONENT_ENV.items() if env.get(var)}
    for comp, default in RUNNING_DEFAULTS.items():
        images.setdefault(comp, default)
    images.setdefault("orchestrator", images["app"])
    head = asyncio.run(stack_head(stack))
    if head is None:
        _print({"error": "no_database", "message": "the database revision is unreadable"})
        return 1
    st = up.initialise(InstalledRelease(version="0.0.0", seq=0, migration_head=head,
                                        images=images, channel=args.channel),
                       args.key.read_text("utf-8"))
    _print(st.to_json())
    return 0


async def stack_head(stack: Any) -> str | None:
    from selfmcp_updater.compose import ComposeMigrator

    return await ComposeMigrator(stack.c).current_head()


def _serve(s: UpdaterSettings) -> int:
    import uvicorn

    from selfmcp_updater.service import Daemon, build_api

    up, store, _ = build_updater(s)
    host, _, port = s.listen.rpartition(":")
    uvicorn.run(build_api(Daemon(up, store, s.tick_s), s.token), host=host or "0.0.0.0",  # noqa: S104
                port=int(port), log_config=None, access_log=False)
    return 0
