"""Running ``docker`` / ``docker compose`` from the provisioner. Arguments are lists, never
a shell string; secrets reach commands through the environment, never argv."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass
class Result:
    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    def tail(self, n: int = 400) -> str:
        text = (self.err.strip() or self.out.strip())
        return text[-n:]


class CommandError(RuntimeError):
    def __init__(self, argv: Sequence[str], res: Result) -> None:
        shown = " ".join(a for a in argv[:6])
        super().__init__(f"{shown}: exit {res.code}: {res.tail()}")
        self.result = res


class Runner(Protocol):
    async def __call__(self, argv: Sequence[str], *, env: Mapping[str, str] | None = None,
                       cwd: str | None = None, wait_s: float = 600,
                       stdin: bytes | None = None) -> Result: ...


async def run(argv: Sequence[str], *, env: Mapping[str, str] | None = None,
              cwd: str | None = None, wait_s: float = 600,
              stdin: bytes | None = None) -> Result:
    full_env = {**os.environ, **(env or {})}
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=full_env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), wait_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return Result(124, "", f"timed out after {wait_s:.0f}s")
    return Result(proc.returncode or 0, out.decode(errors="replace"),
                  err.decode(errors="replace"))
