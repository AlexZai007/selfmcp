"""``docker run`` option allow-list (ARCH §4.14, ADR 0020 #14).

Allowed: ``-i``/``--interactive``, ``--rm``, ``-e``/``--env NAME[=value]``,
``-v``/``--volume <named volume>:<path under /var/lib/ or /data/>[:ro]``. Everything else
(``--privileged``, ``--network``, ``--cap-add``, ``--pid``, ``--device``, bind mounts, the
Docker socket, ``-t``, ``--entrypoint``, ...) rejects the draft with the reason. Reasons name
the option, never its value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from selfmcp_core.connectors import _text as T
from selfmcp_core.connectors.secretscan import secret_value_reason

_VOLUME_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class DockerOptionRejected(ValueError):
    """The message names the option only, never its value (values can be secrets or host
    paths, and reasons are shown to the model)."""


def _opt_name(a: str) -> str:
    """``--opt`` / ``-o`` without any attached value; anything else is not echoed."""
    return a if re.fullmatch(r"--?[A-Za-z][A-Za-z0-9-]{0,40}", a) else "<option>"


@dataclass(frozen=True)
class DockerRun:
    image: str
    args: tuple[str, ...] = ()
    env: dict[str, str | None] = field(default_factory=dict)  # NAME -> value | None (inherit)
    volumes: tuple[tuple[str, str, bool], ...] = ()  # (name, path, read_only)


def _volume(spec: str) -> tuple[str, str, bool]:
    if "docker.sock" in spec:
        raise DockerOptionRejected("mounting the Docker socket is never allowed")
    parts = spec.split(":")
    ro = False
    if len(parts) == 3 and parts[2] in ("ro", "rw"):
        ro = parts[2] == "ro"
        parts = parts[:2]
    if len(parts) != 2:
        raise DockerOptionRejected("volume: only <named volume>:<path>[:ro]")
    name, path = parts
    if not _VOLUME_NAME.match(name):
        raise DockerOptionRejected("volume: bind mounts of host paths are not allowed")
    if not T.volume_path_ok(path):
        raise DockerOptionRejected("volume: the container path must be under "
                                   + " or ".join(T.VOLUME_PATH_PREFIXES))
    return name, path, ro


def parse_docker_run(argv: list[str]) -> DockerRun:
    """``argv`` is everything after ``docker run``. Raises ``DockerOptionRejected``."""
    env: dict[str, str | None] = {}
    vols: list[tuple[str, str, bool]] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if not a.startswith("-"):
            image = a
            if "docker.sock" in " ".join(argv[i:]):
                raise DockerOptionRejected("mounting the Docker socket is never allowed")
            return DockerRun(image=image, args=tuple(argv[i + 1:]), env=env,
                             volumes=tuple(vols))
        name, eq, inline = a.partition("=")
        if name in ("-i", "--interactive", "--rm"):
            if eq:
                raise DockerOptionRejected(f"option {name!r} takes no value")
            i += 1
            continue
        if name in ("-e", "--env", "-v", "--volume"):
            if eq and name.startswith("--"):
                val = inline
                i += 1
            else:
                if eq or i + 1 >= len(argv):
                    raise DockerOptionRejected(f"option {name!r} needs a value")
                val = argv[i + 1]
                i += 2
            if name in ("-e", "--env"):
                k, has, v = val.partition("=")
                if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
                    raise DockerOptionRejected("-e: bad environment variable name")
                if secret_value_reason(k) is not None:  # ``-e <token>``: a value, not a name
                    raise DockerOptionRejected("-e: the variable name looks like a secret")
                env[k] = v if has else None
            else:
                vols.append(_volume(val))
            continue
        if re.fullmatch(r"-[a-zA-Z]{2,}", a):  # combined short flags, e.g. -it
            bad = [c for c in a[1:] if c != "i"]
            if not bad:
                i += 1
                continue
            raise DockerOptionRejected(f"option -{''.join(sorted(set(bad)))} is not allowed")
        raise DockerOptionRejected(f"option {_opt_name(name)!r} is not allowed")
    raise DockerOptionRejected("no image given")
