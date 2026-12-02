"""``$secret`` refs in arguments (ARCH §4.4, §4.5).

A ref is ``{"$secret": "<vault item>/<field>"}`` placed at a JSON-pointer path the
catalog entry declares as a secret slot. A ref anywhere else is ``secret_not_allowed``.
Resolved values are registered with the scrubber before they leave this module, so
every persisted or returned string can be cleaned of them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from selfmcp_core.contracts import SecretNotAllowed, SecretResolver, VaultLocked
from selfmcp_core.scrub import Scrubber, default_scrubber
from selfmcp_core.testing.fakes import DictSecretResolver

SECRET_KEY = "$secret"  # noqa: S105 - the ref marker, not a secret


def _esc(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def find_refs(obj: Any, path: str = "") -> list[tuple[str, Any]]:
    """All (json pointer, ref value) pairs; a malformed ref is returned with value None."""
    out: list[tuple[str, Any]] = []
    if isinstance(obj, dict):
        if SECRET_KEY in obj:
            ref = obj[SECRET_KEY]
            ok = len(obj) == 1 and isinstance(ref, str) and ref.strip()
            out.append((path or "/", ref if ok else None))
            return out
        for k, v in obj.items():
            out += find_refs(v, f"{path}/{_esc(str(k))}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += find_refs(v, f"{path}/{i}")
    return out


def _slot_matches(pointer: str, slot: str) -> bool:
    a, b = pointer.split("/"), slot.split("/")
    return len(a) == len(b) and all(s in ("*", p) for p, s in zip(a, b, strict=True))


def check_slots(refs: Sequence[tuple[str, Any]], slots: Sequence[str]) -> None:
    for pointer, ref in refs:
        if ref is None:
            raise SecretNotAllowed(f"malformed $secret at {pointer}: use "
                                   '{"$secret": "<item>/<field>"} alone')
        if not any(_slot_matches(pointer, s) for s in slots):
            raise SecretNotAllowed(f"$secret is not allowed at {pointer}; "
                                   "pass secrets only in fields marked secret")


def _set(obj: Any, pointer: str, value: str) -> Any:
    if pointer in ("", "/"):
        return value
    parts = [p.replace("~1", "/").replace("~0", "~") for p in pointer.split("/")[1:]]
    cur = obj
    for p in parts[:-1]:
        cur = cur[int(p)] if isinstance(cur, list) else cur[p]
    last = parts[-1]
    if isinstance(cur, list):
        cur[int(last)] = value
    else:
        cur[last] = value
    return obj


def _copy(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _copy(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_copy(v) for v in obj]
    return obj


async def inject(args: dict[str, Any], refs: Sequence[tuple[str, Any]],
                 resolver: SecretResolver, *, upstream_id: str,
                 scrubber: Scrubber | None = None) -> dict[str, Any]:
    """Return a copy of ``args`` with every ref replaced by its value."""
    if not refs:
        return args
    scrubber = scrubber or default_scrubber
    out = _copy(args)
    for pointer, ref in refs:
        value = await resolver.resolve(str(ref), upstream_id=upstream_id, slot=pointer)
        scrubber.add_secret(value)
        out = _set(out, pointer, value)
    result: dict[str, Any] = out
    return result


def ref_allowed(ref: str, upstream_id: str,
                bindings: Mapping[str, Sequence[str]]) -> bool:
    """Deny by default (ARCH §4.5, §6.5): a ref goes only to the upstreams bound to it in
    ``bindings``, or to the upstream it is named after (``<ns>/...`` or ``u_<ns>/...``)."""
    if upstream_id in bindings.get(ref, ()):
        return True
    item = ref.split("/", 1)[0]
    ns = upstream_id[2:] if upstream_id.startswith("u_") else upstream_id
    return "/" in ref and item in (ns, upstream_id)


class BoundSecretResolver:
    """Wraps whatever resolver fills the ``secrets`` slot and enforces ``ref_allowed``
    before any value is looked up, for argument slots and header secrets alike."""

    def __init__(self, inner: Callable[[], SecretResolver | None],
                 bindings: Mapping[str, Sequence[str]] | None = None) -> None:
        self._inner = inner
        self.bindings = {k: tuple(v) for k, v in (bindings or {}).items()}

    async def resolve(self, ref: str, *, upstream_id: str, slot: str) -> str:
        if not ref_allowed(ref, upstream_id, self.bindings):
            raise SecretNotAllowed(f"secret {ref} is not bound to this service; bind it with "
                                   "SELFMCP_GATEWAY_SECRET_BINDINGS or name it <namespace>/...")
        inner = self._inner()
        if inner is None:
            raise VaultLocked("no secret resolver configured")
        return await inner.resolve(ref, upstream_id=upstream_id, slot=slot)


def dev_secret_resolver(path: Path, bindings: Mapping[str, Sequence[str]] | None = None,
                        ) -> DictSecretResolver:
    """M1 secrets stub (M2: vaultd client): ``KEY=VALUE`` lines from ``dev.env``.

    Every value is registered with the process scrubber at load time. Binding is enforced
    by ``BoundSecretResolver`` in the gateway (``bindings`` here can only narrow further;
    the gateway passes none).
    """
    return DictSecretResolver.from_env_file(
        path, bindings={k: set(v) for k, v in (bindings or {}).items()},
        scrubber=default_scrubber)
