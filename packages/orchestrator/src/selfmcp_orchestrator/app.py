"""The orchestrator's allow-listed HTTP API (bearer token, core network only).

  POST   /installs                 InstallSpec -> InstallResult (queued)
  GET    /installs/{id}[?wait=s]   InstallResult
  DELETE /artifacts/{key}          drop an artifact volume nobody runs
  POST   /sandbox                  SandboxSpec -> SandboxResult (scaffold tests, no network)
  GET    /runners                  [RunnerStatus]
  POST   /runners/{id}/start       RunSpec -> RunnerStatus   (409 if running or busy)
  POST   /runners/{id}/ensure      RunSpec -> RunnerStatus   (on-demand: start if needed)
  POST   /runners/{id}/restart     RunSpec -> RunnerStatus   (stop, wait, start)
  POST   /runners/{id}/touch       -> RunnerStatus           (mark used, idle timer)
  POST   /runners/{id}/stop        -> RunnerStatus
  POST   /runners/{id}/remove      -> RemoveResult           (volumes -> trash, verified)
  GET    /runners/{id}             RunnerStatus
  GET    /runners/{id}/logs?tail=n {"text"} scrubbed
  GET    /runners/{id}/stats       memory / pids
  POST   /runners/{id}/scrub       {"values": [...], "ttl_s": n|null} register log values
  GET    /runners/{id}/volumes/{name}/usage  {"bytes"}
  GET    /healthz                  engine + mode (no auth)
Nothing else of the Docker API is reachable through here.
"""

from __future__ import annotations

import contextlib
import hmac
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from selfmcp_orchestrator.engine import OrchError, Orchestrator
from selfmcp_orchestrator.models import (
    INSTANCE_RE,
    KEY_RE,
    VOLUME_NAME_RE,
    InstallSpec,
    RunSpec,
    SandboxSpec,
)

MAX_BODY = 48 * 1024 * 1024


class BadPath(Exception):
    pass


class BodyTooLarge(Exception):
    pass


async def read_body(req: Request) -> bytes:
    """Read the body with a hard limit; Content-Length is a hint, never trusted."""
    buf = bytearray()
    async for chunk in req.stream():
        buf += chunk
        if len(buf) > MAX_BODY:
            raise BodyTooLarge
    return bytes(buf)


def checked(value: str, rx: re.Pattern[str], what: str) -> str:
    if not rx.match(value):
        raise BadPath(what)
    return value


class ScrubBody(BaseModel):
    values: list[str] = Field(max_length=256)
    ttl_s: float | None = Field(None, gt=0, le=7 * 86400)


def _json(model: BaseModel | list[Any] | dict[str, Any], status: int = 200) -> JSONResponse:
    if isinstance(model, BaseModel):
        return JSONResponse(model.model_dump(mode="json"), status)
    if isinstance(model, list):
        return JSONResponse([m.model_dump(mode="json") if isinstance(m, BaseModel) else m
                             for m in model], status)
    return JSONResponse(model, status)


def build_app(orch: Orchestrator, token: str, *, manage_lifecycle: bool = True) -> Starlette:
    if not token or len(token) < 16:
        raise ValueError("SELFMCP_ORCH_TOKEN must be set (>= 16 chars)")

    Handler = Callable[[Request], Awaitable[Response]]

    def guarded(fn: Handler) -> Handler:
        async def inner(req: Request) -> Response:
            got = req.headers.get("authorization", "")
            if not (got.startswith("Bearer ")
                    and hmac.compare_digest(got[7:].encode(), token.encode())):
                return JSONResponse({"error": "unauthorized"}, 401)
            if int(req.headers.get("content-length") or 0) > MAX_BODY:
                return JSONResponse({"error": "body too large"}, 413)
            try:
                return await fn(req)
            except BodyTooLarge:
                return JSONResponse({"error": "body too large"}, 413)
            except BadPath as e:
                return JSONResponse({"error": f"invalid {e}", "code": "invalid"}, 422)
            except ValidationError as e:
                errs = [{"loc": list(x["loc"]), "msg": x["msg"]} for x in e.errors()]
                return JSONResponse({"error": "invalid", "code": "invalid", "details": errs},
                                    422)
            except OrchError as e:
                return JSONResponse({"error": e.message, "code": e.code}, e.status)
            except ValueError:
                return JSONResponse({"error": "bad JSON", "code": "invalid"}, 400)
        return inner

    def path_instance(req: Request) -> str:
        return checked(str(req.path_params["instance"]), INSTANCE_RE, "instance id")

    async def run_spec(req: Request) -> RunSpec:
        spec = RunSpec.model_validate_json(await read_body(req))
        if spec.instance != path_instance(req):
            raise OrchError("instance in path and body differ")
        return spec

    async def install(req: Request) -> Response:
        return _json(await orch.install(InstallSpec.model_validate_json(await read_body(req))), 202)

    async def install_get(req: Request) -> Response:
        iid = str(req.path_params["iid"])
        wait = min(float(req.query_params.get("wait", "0") or 0), 60.0)
        if wait > 0:
            return _json(await orch.wait_install(iid, wait))
        return _json(orch.install_status(iid))

    async def artifact_drop(req: Request) -> Response:
        await orch.drop_artifact(checked(str(req.path_params["key"]), KEY_RE, "artifact key"))
        return Response(status_code=204)

    async def sandbox(req: Request) -> Response:
        return _json(await orch.sandbox(SandboxSpec.model_validate_json(await read_body(req))))

    async def runners(req: Request) -> Response:
        return _json(orch.list_runners())

    async def start(req: Request) -> Response:
        return _json(await orch.start(await run_spec(req)))

    async def ensure(req: Request) -> Response:
        return _json(await orch.ensure(await run_spec(req)))

    async def restart(req: Request) -> Response:
        return _json(await orch.restart(await run_spec(req)))

    async def touch(req: Request) -> Response:
        return _json(await orch.touch(path_instance(req)))

    async def stop(req: Request) -> Response:
        return _json(await orch.stop(path_instance(req)))

    async def remove(req: Request) -> Response:
        return _json(await orch.remove(path_instance(req)))

    async def status(req: Request) -> Response:
        return _json(orch.status(path_instance(req)))

    async def logs(req: Request) -> Response:
        tail = int(req.query_params.get("tail", "200"))
        return _json({"text": await orch.logs(path_instance(req), tail)})

    async def stats(req: Request) -> Response:
        return _json(await orch.stats(path_instance(req)))

    async def scrub(req: Request) -> Response:
        body = ScrubBody.model_validate_json(await read_body(req))
        orch.register_scrub(path_instance(req), body.values, body.ttl_s)
        return Response(status_code=204)

    async def usage(req: Request) -> Response:
        name = checked(str(req.path_params["name"]), VOLUME_NAME_RE, "volume name")
        n = await orch.volume_usage(path_instance(req), name)
        return _json({"bytes": n})

    async def clear(req: Request) -> Response:
        name = checked(str(req.path_params["name"]), VOLUME_NAME_RE, "volume name")
        return _json(await orch.clear_volume(path_instance(req), name))

    async def healthz(req: Request) -> Response:
        return _json({"ok": True, "engine": orch.docker.engine_version,
                      "api": ".".join(map(str, orch.docker.api)),
                      "socket_mode": "subpath" if orch.subpath else "instance-volume"})

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        if manage_lifecycle:
            await orch.startup()
        try:
            yield
        finally:
            if manage_lifecycle:
                await orch.shutdown()

    i = "/runners/{instance}"
    routes = [
        Route("/installs", guarded(install), methods=["POST"]),
        Route("/installs/{iid}", guarded(install_get), methods=["GET"]),
        Route("/artifacts/{key}", guarded(artifact_drop), methods=["DELETE"]),
        Route("/sandbox", guarded(sandbox), methods=["POST"]),
        Route("/runners", guarded(runners), methods=["GET"]),
        Route(f"{i}/start", guarded(start), methods=["POST"]),
        Route(f"{i}/ensure", guarded(ensure), methods=["POST"]),
        Route(f"{i}/restart", guarded(restart), methods=["POST"]),
        Route(f"{i}/touch", guarded(touch), methods=["POST"]),
        Route(f"{i}/stop", guarded(stop), methods=["POST"]),
        Route(f"{i}/remove", guarded(remove), methods=["POST"]),
        Route(i, guarded(status), methods=["GET"]),
        Route(f"{i}/logs", guarded(logs), methods=["GET"]),
        Route(f"{i}/stats", guarded(stats), methods=["GET"]),
        Route(f"{i}/scrub", guarded(scrub), methods=["POST"]),
        Route(f"{i}/volumes/{{name}}/usage", guarded(usage), methods=["GET"]),
        Route(f"{i}/volumes/{{name}}/clear", guarded(clear), methods=["POST"]),
        Route("/healthz", healthz, methods=["GET"]),
    ]
    return Starlette(routes=routes, lifespan=lifespan)
