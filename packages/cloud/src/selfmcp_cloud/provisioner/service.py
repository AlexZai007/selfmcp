"""The provisioner's HTTP API (cloud network only, bearer token; ADR 0104).

JSON in and out. The web side is the only caller; every call names a tenant the control
plane recorded. Long work (create) runs as a job the caller polls.
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from selfmcp_cloud.names import NAME_RE
from selfmcp_cloud.provisioner import files as F
from selfmcp_cloud.provisioner.ops import OpError, Ops, Target
from selfmcp_cloud.provisioner.shell import CommandError

log = logging.getLogger("selfmcp.cloud.provisioner")
Handler = Callable[[Request, dict[str, Any]], Awaitable[Any]]


def create_app(ops: Ops, token: str, *, adopt_dirs: tuple[str, ...] = ()) -> Starlette:
    if len(token) < 32:
        raise RuntimeError("SELFMCP_CLOUD_PROVISIONER_TOKEN must be at least 32 characters")

    def target(b: dict[str, Any]) -> tuple[Target, bool]:
        name = str(b.get("name") or "")
        if not NAME_RE.match(name):
            raise OpError("bad tenant name")
        adopted = bool(b.get("adopted"))
        t = Target(name=name, project=str(b.get("project") or ""), dir=str(b.get("dir") or ""))
        if adopted and t.dir not in adopt_dirs:
            raise OpError("this folder is not one the host may adopt")
        t.check(ops.root, adopted)
        return t, adopted

    def spec(b: dict[str, Any], t: Target) -> F.TenantSpec:
        url = str(b.get("public_url") or "")
        if not url.startswith("https://") or any(c in url for c in " \n\"'`$"):
            raise OpError("bad public URL")
        tel = str(b.get("telemetry_endpoint") or "")
        if tel and (not tel.startswith("https://") or any(c in tel for c in " \n\"'`$")):
            raise OpError("bad statistics endpoint")
        port = int(b.get("port") or 0)
        if not 1024 < port < 65535:
            raise OpError("bad port")
        return F.TenantSpec(name=t.name, project=t.project, port=port, public_url=url,
                            limits=F.Limits.from_dict(dict(b.get("limits") or {})),
                            telemetry_endpoint=tel, fw_dir=ops.fw_dir)

    def route(fn: Handler) -> Callable[[Request], Awaitable[JSONResponse]]:
        async def run(request: Request) -> JSONResponse:
            got = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            if not hmac.compare_digest(got, token):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            try:
                body = await request.json() if request.method == "POST" else {}
                if not isinstance(body, dict):
                    raise OpError("the request must be a JSON object")
                return JSONResponse(await fn(request, body))
            except (OpError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            except CommandError as exc:
                log.warning("command failed: %s", exc)
                return JSONResponse({"error": str(exc)[:400]}, status_code=502)
        return run

    async def create(rq: Request, b: dict[str, Any]) -> Any:
        t, _ = target(b)
        host = str(b.get("host") or "")
        return ops.start_create(t, spec(b, t), host).as_dict()

    async def job(rq: Request, b: dict[str, Any]) -> Any:
        j = ops.jobs.get(rq.path_params["name"])
        return j.as_dict() if j else {"state": "none"}

    async def setup_token(rq: Request, b: dict[str, Any]) -> Any:
        t, _ = target(b)
        return {"setup_token": await ops.setup_token(t)}

    async def suspend(rq: Request, b: dict[str, Any]) -> Any:
        t, adopted = target(b)
        await ops.suspend(t, adopted)
        return {"ok": True}

    async def resume(rq: Request, b: dict[str, Any]) -> Any:
        t, adopted = target(b)
        await ops.resume(t, adopted)
        return {"ok": True}

    async def limits(rq: Request, b: dict[str, Any]) -> Any:
        t, adopted = target(b)
        if adopted:
            raise OpError("the owner's own stack keeps its installer limits")
        await ops.set_limits(t, spec(b, t))
        return {"ok": True}

    async def delete(rq: Request, b: dict[str, Any]) -> Any:
        t, adopted = target(b)
        if adopted:
            raise OpError("the owner's own stack cannot be deleted from the console")
        return {"trash": await ops.delete_to_trash(t)}

    async def update(rq: Request, b: dict[str, Any]) -> Any:
        t, adopted = target(b)
        images = ops.release_images()
        return await ops.update(t, images, adopted=adopted)

    async def usage(rq: Request, b: dict[str, Any]) -> Any:
        t, _ = target(b)
        return await ops.usage(t)

    async def version(rq: Request, b: dict[str, Any]) -> Any:
        t, _ = target(b)
        return {"version": await ops.app_version(t)}

    async def stats(rq: Request, b: dict[str, Any]) -> Any:
        return await ops.stats()

    async def disk(rq: Request, b: dict[str, Any]) -> Any:
        return await ops.disk()

    async def release(rq: Request, b: dict[str, Any]) -> Any:
        return ops.release_images()

    async def front(rq: Request, b: dict[str, Any]) -> Any:
        text = str(b.get("caddyfile") or "")
        if not text.strip():
            raise OpError("empty Caddyfile")
        await ops.write_front(text)
        return {"ok": True}

    async def trash(rq: Request, b: dict[str, Any]) -> Any:
        return {"trash": ops.trash_list()}

    async def purge(rq: Request, b: dict[str, Any]) -> Any:
        await ops.purge(str(b.get("id") or ""))
        return {"ok": True}

    async def healthz(rq: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    P = ["POST"]
    routes = [
        Route("/healthz", healthz),
        Route("/v1/tenants/create", route(create), methods=P),
        Route("/v1/jobs/{name}", route(job)),
        Route("/v1/tenants/setup-token", route(setup_token), methods=P),
        Route("/v1/tenants/suspend", route(suspend), methods=P),
        Route("/v1/tenants/resume", route(resume), methods=P),
        Route("/v1/tenants/limits", route(limits), methods=P),
        Route("/v1/tenants/delete", route(delete), methods=P),
        Route("/v1/tenants/update", route(update), methods=P),
        Route("/v1/tenants/usage", route(usage), methods=P),
        Route("/v1/tenants/version", route(version), methods=P),
        Route("/v1/stats", route(stats)),
        Route("/v1/disk", route(disk)),
        Route("/v1/release", route(release)),
        Route("/v1/front", route(front), methods=P),
        Route("/v1/trash", route(trash)),
        Route("/v1/trash/purge", route(purge), methods=P),
    ]
    return Starlette(routes=routes)
