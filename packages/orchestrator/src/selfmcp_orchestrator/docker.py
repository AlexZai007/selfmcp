"""Minimal async Docker Engine API client over the Unix socket (httpx, no docker SDK).

Only the calls the orchestrator needs. The API version is negotiated down from 1.45 to
what the daemon speaks; features that need 1.45 (volume ``subpath``) are checked by the
caller (``Docker.api >= (1, 45)``). ``tcp://host:port`` is accepted for test daemons only.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import struct
import tarfile
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

TARGET_API = (1, 45)
MIN_API = (1, 41)


class DockerError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"docker {status}: {message}")
        self.status = status
        self.message = message


def _parse_api(v: str) -> tuple[int, int]:
    a, b = v.split(".", 1)
    return int(a), int(b)


def demux(raw: bytes) -> tuple[bytes, bytes]:
    """Split Docker's multiplexed log stream into (stdout, stderr). Non-multiplexed input
    (TTY containers) is returned as stdout."""
    out, err = bytearray(), bytearray()
    i = 0
    if len(raw) >= 8 and raw[0] in (0, 1, 2) and raw[1:4] == b"\x00\x00\x00":
        while i + 8 <= len(raw):
            kind = raw[i]
            (size,) = struct.unpack(">I", raw[i + 4:i + 8])
            chunk = raw[i + 8:i + 8 + size]
            (err if kind == 2 else out).extend(chunk)
            i += 8 + size
        return bytes(out), bytes(err)
    return raw, b""


def tar_of(files: Mapping[str, bytes], mode: int = 0o644, uid: int = 0) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.uid = info.gid = uid
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@dataclass
class Docker:
    socket: str = "/var/run/docker.sock"
    api: tuple[int, int] = TARGET_API
    timeout_s: float = 60.0

    def __post_init__(self) -> None:
        if self.socket.startswith("tcp://"):
            transport = httpx.AsyncHTTPTransport()
            base = "http://" + self.socket[len("tcp://"):]
        else:
            transport = httpx.AsyncHTTPTransport(uds=self.socket)
            base = "http://docker"
        self._client = httpx.AsyncClient(transport=transport, base_url=base,
                                         timeout=self.timeout_s)
        self.engine_version = ""

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ plumbing
    def _url(self, path: str) -> str:
        return f"/v{self.api[0]}.{self.api[1]}{path}"

    async def _req(self, method: str, path: str, *, params: Mapping[str, Any] | None = None,
                   json_body: Any = None, content: bytes | None = None,
                   headers: Mapping[str, str] | None = None, ok: tuple[int, ...] = (),
                   timeout: float | None = None) -> httpx.Response:  # noqa: ASYNC109
        kw: dict[str, Any] = {"params": params, "headers": headers}
        if json_body is not None:
            kw["json"] = json_body
        if content is not None:
            kw["content"] = content
        if timeout is not None:
            kw["timeout"] = timeout
        r = await self._client.request(method, self._url(path), **kw)
        if r.status_code >= 400 and r.status_code not in ok:
            try:
                msg = r.json().get("message", r.text)
            except ValueError:
                msg = r.text
            raise DockerError(r.status_code, str(msg)[:500])
        return r

    async def negotiate(self) -> tuple[int, int]:
        r = await self._client.get("/version")
        r.raise_for_status()
        info = r.json()
        self.engine_version = str(info.get("Version", ""))
        server = _parse_api(str(info.get("ApiVersion", "1.41")))
        if server < MIN_API:
            raise DockerError(400, f"Docker API {server} is older than {MIN_API}")
        self.api = min(server, TARGET_API)
        return self.api

    @property
    def supports_subpath(self) -> bool:
        return self.api >= (1, 45)

    # ------------------------------------------------------------------ images
    async def image_inspect(self, ref: str) -> dict[str, Any] | None:
        r = await self._req("GET", f"/images/{quote(ref, safe='')}/json", ok=(404,))
        return None if r.status_code == 404 else dict(r.json())

    async def image_pull(self, ref: str) -> None:
        name, _, digest = ref.partition("@")
        params = {"fromImage": name, "tag": digest} if digest else {"fromImage": ref}
        async with self._client.stream("POST", self._url("/images/create"), params=params,
                                       timeout=600) as r:
            body = await r.aread()
        if r.status_code >= 400:
            raise DockerError(r.status_code, body.decode(errors="replace")[:500])
        for line in body.splitlines():
            with contextlib.suppress(ValueError):
                msg = json.loads(line)
                if isinstance(msg, dict) and msg.get("error"):
                    raise DockerError(500, str(msg["error"])[:500])

    # ------------------------------------------------------------------ containers
    async def containers(self, labels: Mapping[str, str | None]) -> list[dict[str, Any]]:
        flt = [k if v is None else f"{k}={v}" for k, v in labels.items()]
        r = await self._req("GET", "/containers/json",
                            params={"all": "1", "filters": json.dumps({"label": flt})})
        return list(r.json())

    async def create(self, name: str, body: Mapping[str, Any]) -> str:
        r = await self._req("POST", "/containers/create", params={"name": name},
                            json_body=dict(body))
        return str(r.json()["Id"])

    async def put_archive(self, cid: str, path: str, tar: bytes) -> None:
        await self._req("PUT", f"/containers/{cid}/archive", params={"path": path},
                        content=tar, headers={"Content-Type": "application/x-tar"})

    async def start(self, cid: str) -> None:
        await self._req("POST", f"/containers/{cid}/start", ok=(304,))

    async def stop(self, cid: str, timeout_s: int) -> None:
        await self._req("POST", f"/containers/{cid}/stop", params={"t": str(timeout_s)},
                        ok=(304, 404), timeout=timeout_s + 30)

    async def kill(self, cid: str) -> None:
        await self._req("POST", f"/containers/{cid}/kill", ok=(404, 409))

    async def wait(self, cid: str, timeout_s: float) -> int:
        r = await self._req("POST", f"/containers/{cid}/wait", timeout=timeout_s + 5,
                            params={"condition": "not-running"})
        return int(r.json().get("StatusCode", -1))

    async def remove(self, cid: str, *, force: bool = True) -> None:
        await self._req("DELETE", f"/containers/{cid}",
                        params={"force": "1" if force else "0", "v": "0"}, ok=(404, 409))

    async def inspect(self, cid: str) -> dict[str, Any] | None:
        r = await self._req("GET", f"/containers/{cid}/json", ok=(404,))
        return None if r.status_code == 404 else dict(r.json())

    async def logs(self, cid: str, tail: int = 200) -> tuple[bytes, bytes]:
        r = await self._req("GET", f"/containers/{cid}/logs",
                            params={"stdout": "1", "stderr": "1", "tail": str(tail)}, ok=(404,))
        return (b"", b"") if r.status_code == 404 else demux(r.content)

    async def stats(self, cid: str) -> dict[str, Any]:
        r = await self._req("GET", f"/containers/{cid}/stats", params={"stream": "0"})
        return dict(r.json())

    async def run_to_end(self, name: str, body: Mapping[str, Any], timeout_s: float, *,
                         archive: tuple[str, bytes] | None = None) -> tuple[int, bytes, bytes]:
        """Create, start, wait (kill on timeout), collect logs, remove."""
        cid = await self.create(name, body)
        try:
            if archive:
                await self.put_archive(cid, archive[0], archive[1])
            await self.start(cid)
            try:
                code = await asyncio.wait_for(self.wait(cid, timeout_s), timeout_s)
            except TimeoutError:
                await self.kill(cid)
                code = 124
            out, err = await self.logs(cid, tail=5000)
            return code, out, err
        finally:
            await self.remove(cid)

    async def archive_to_file(self, cid: str, path: str, dest: str, *,
                              max_bytes: int) -> None:
        """Stream ``GET /containers/{id}/archive`` (a tar holding ``path``) into ``dest``;
        works on a stopped container, volumes included. Refuses past ``max_bytes``."""
        n = 0
        async with self._client.stream("GET", self._url(f"/containers/{cid}/archive"),
                                       params={"path": path}, timeout=600) as r:
            if r.status_code >= 400:
                body = await r.aread()
                raise DockerError(r.status_code, body.decode(errors="replace")[:500])
            with open(dest, "wb") as fh:  # noqa: ASYNC230  (local temp file, chunked)
                async for chunk in r.aiter_bytes(1 << 20):
                    n += len(chunk)
                    if n > max_bytes:
                        raise DockerError(413, "build output is larger than the cap")
                    fh.write(chunk)

    async def image_load(self, tar_path: str) -> str:
        """``POST /images/load`` from a local tar file (streamed); returns the loaded image
        reference (``name:tag`` or ``sha256:<id>``) the daemon reports."""
        async def body() -> AsyncIterator[bytes]:
            with open(tar_path, "rb") as fh:  # noqa: ASYNC230
                while chunk := fh.read(1 << 20):
                    yield chunk

        r = await self._client.request("POST", self._url("/images/load"),
                                       params={"quiet": "1"}, content=body(), timeout=600,
                                       headers={"Content-Type": "application/x-tar"})
        text = r.text
        if r.status_code >= 400:
            raise DockerError(r.status_code, text[:500])
        loaded = ""
        for line in text.splitlines():
            with contextlib.suppress(ValueError):
                msg = json.loads(line)
                if isinstance(msg, dict):
                    if msg.get("error"):
                        raise DockerError(500, str(msg["error"])[:500])
                    stream = str(msg.get("stream", ""))
                    for prefix in ("Loaded image ID: ", "Loaded image: "):
                        if stream.startswith(prefix):
                            loaded = stream[len(prefix):].strip()
        if not loaded:
            raise DockerError(500, "image load reported no image")
        return loaded

    async def image_remove(self, ref: str) -> None:
        await self._req("DELETE", f"/images/{quote(ref, safe='')}", params={"force": "1"},
                        ok=(404, 409))

    async def events(self, labels: Mapping[str, str]) -> AsyncIterator[dict[str, Any]]:
        flt = {"type": ["container"], "label": [f"{k}={v}" for k, v in labels.items()]}
        async with self._client.stream("GET", self._url("/events"), timeout=None,
                                       params={"filters": json.dumps(flt)}) as r:
            async for line in r.aiter_lines():
                with contextlib.suppress(ValueError):
                    yield json.loads(line)

    # ------------------------------------------------------------------ networks
    async def networks(self, labels: Mapping[str, str | None]) -> list[dict[str, Any]]:
        flt = [k if v is None else f"{k}={v}" for k, v in labels.items()]
        r = await self._req("GET", "/networks", params={"filters": json.dumps({"label": flt})})
        return list(r.json())

    async def network_inspect(self, name: str) -> dict[str, Any] | None:
        r = await self._req("GET", f"/networks/{name}", ok=(404,))
        return None if r.status_code == 404 else dict(r.json())

    async def network_create(self, body: Mapping[str, Any]) -> str:
        r = await self._req("POST", "/networks/create", json_body=dict(body))
        return str(r.json()["Id"])

    async def network_remove(self, name: str) -> None:
        await self._req("DELETE", f"/networks/{name}", ok=(404,))

    async def network_connect(self, net: str, cid: str) -> None:
        await self._req("POST", f"/networks/{net}/connect", json_body={"Container": cid},
                        ok=(403,))  # 403: already connected

    async def network_disconnect(self, net: str, cid: str) -> None:
        await self._req("POST", f"/networks/{net}/disconnect",
                        json_body={"Container": cid, "Force": True}, ok=(404, 500))

    # ------------------------------------------------------------------ volumes
    async def volume_inspect(self, name: str) -> dict[str, Any] | None:
        r = await self._req("GET", f"/volumes/{name}", ok=(404,))
        return None if r.status_code == 404 else dict(r.json())

    async def volume_create(self, name: str, labels: Mapping[str, str],
                            driver_opts: Mapping[str, str] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"Name": name, "Labels": dict(labels)}
        if driver_opts:
            body.update(Driver="local", DriverOpts=dict(driver_opts))
        r = await self._req("POST", "/volumes/create", json_body=body)
        return dict(r.json())

    async def volume_remove(self, name: str) -> None:
        await self._req("DELETE", f"/volumes/{name}", ok=(404,))

    async def volumes(self, labels: Mapping[str, str | None]) -> list[dict[str, Any]]:
        flt = [k if v is None else f"{k}={v}" for k, v in labels.items()]
        r = await self._req("GET", "/volumes", params={"filters": json.dumps({"label": flt})})
        return list(r.json().get("Volumes") or [])
