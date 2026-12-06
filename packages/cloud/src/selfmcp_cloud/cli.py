"""``selfmcp-cloud``: run the web side or the provisioner, and the host's one-off commands.

  selfmcp-cloud web                  landing, sign-up, console, TLS ask (no Docker access)
  selfmcp-cloud provisioner          the Docker-holding API (cloud network only)
  selfmcp-cloud admin-setup          print a one-time console setup link (2 hours)
  selfmcp-cloud adopt NAME --dir D --project P --port N --host H [--alias A ...]
                                     record an existing stack as a tenant (the owner's own)
  selfmcp-cloud invite [--note N] [--uses U] [--days D]
                                     print a new invite code
  selfmcp-cloud front                re-render and reload the front proxy
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from selfmcp_cloud.config import CloudConfig


def _control(cfg: CloudConfig):  # type: ignore[no-untyped-def]
    from selfmcp_cloud.control import Control
    from selfmcp_cloud.store import Store
    from selfmcp_cloud.web.client import HttpProvisioner

    store = Store(Path(cfg.state_dir) / "cloud.sqlite3")
    return Control(cfg, store, HttpProvisioner(cfg.provisioner_url, cfg.provisioner_token))


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s "
                                                   "%(message)s")
    p = argparse.ArgumentParser(prog="selfmcp-cloud")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("web")
    sub.add_parser("provisioner")
    adm = sub.add_parser("admin-setup")
    adm.add_argument("--reset", action="store_true",
                     help="also when the console has an owner (replaces password and code)")
    sub.add_parser("front")
    a = sub.add_parser("adopt")
    a.add_argument("name")
    a.add_argument("--dir", required=True)
    a.add_argument("--project", required=True)
    a.add_argument("--port", type=int, required=True)
    a.add_argument("--host", required=True, help="the stack's SELFMCP_PUBLIC_URL host")
    a.add_argument("--alias", action="append", default=[])
    i = sub.add_parser("invite")
    i.add_argument("--note", default="")
    i.add_argument("--uses", type=int, default=1)
    i.add_argument("--days", type=float, default=14)
    args = p.parse_args(argv)
    cfg = CloudConfig.from_env()

    if args.cmd == "web":
        import uvicorn

        from selfmcp_cloud.web.app import create_app

        host, _, port = cfg.web_listen.rpartition(":")
        uvicorn.run(create_app(_control(cfg)), host=host, port=int(port),
                    proxy_headers=False, server_header=False, access_log=False,
                    log_config=None)
    elif args.cmd == "provisioner":
        import uvicorn

        from selfmcp_cloud.provisioner.ops import Ops
        from selfmcp_cloud.provisioner.service import create_app as prov_app

        pkg = Path(__file__).parent
        ops = Ops(root=cfg.root, bundle_dir=Path(os.environ.get(
                      "SELFMCP_CLOUD_BUNDLE_DIR", "/opt/selfmcp-cloud-bundle/stack")),
                  welcome_dir=pkg / "welcome",
                  helper_image=os.environ.get("SELFMCP_CLOUD_IMAGE", "selfmcp-cloud:dev"),
                  fw_dir=cfg.fw_dir, tls_verify=cfg.tls == "acme",
                  probe_ip=cfg.probe_ip or cfg.public_ip,
                  front_container=os.environ.get("SELFMCP_CLOUD_FRONT_CONTAINER",
                                                 "selfmcp-cloud-front-1"))
        adopt = tuple(x for x in os.environ.get("SELFMCP_CLOUD_ADOPT_DIRS",
                                                "/opt/selfmcp").split(",") if x)
        uvicorn.run(prov_app(ops, cfg.provisioner_token, adopt_dirs=adopt),
                    host="0.0.0.0", port=8701, access_log=False,  # noqa: S104 cloud net only
                    server_header=False, log_config=None)
    elif args.cmd == "admin-setup":
        from selfmcp_cloud.web.auth import AdminAuth

        c = _control(cfg)
        auth = AdminAuth(c.store)
        if auth.exists() and not args.reset:
            print("the console is set up; --reset makes a link that replaces its sign-in",
                  file=sys.stderr)
            sys.exit(3)
        token = auth.issue_setup()
        print(f"{c.admin_url()}/setup?t={token}")
        print("Open it within two hours. It replaces any earlier setup link.", file=sys.stderr)
    elif args.cmd == "adopt":
        c = _control(cfg)
        t = asyncio.run(c.adopt(name=args.name, dir=args.dir, project=args.project,
                                port=args.port, primary_host=args.host,
                                aliases=list(args.alias)))
        print(f"tenant {t.name}: {t.url} (port {t.port}, project {t.project})")
    elif args.cmd == "invite":
        c = _control(cfg)
        _inv, code = c.store.create_invite(note=args.note, max_uses=args.uses,
                                           ttl_days=args.days or None)
        c.store.audit("owner", "invite.create", f"cli note={args.note}")
        print(code)
    elif args.cmd == "front":
        c = _control(cfg)
        asyncio.run(c.sync_front())
        print("front proxy reloaded")


if __name__ == "__main__":  # pragma: no cover
    main()
