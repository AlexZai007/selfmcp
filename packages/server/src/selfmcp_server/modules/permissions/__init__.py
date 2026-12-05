"""Owner-configurable approvals (ADR 0096): which actions the owner's AI may do directly
and which still go through an approval link.

One small owner-only JSON file under the data directory holds a preset and per-action
overrides (plus per-MCP overrides for tools that change data or send). Missing file =
the ``full`` preset (owner decision 2026-12-05). Floors that no setting changes: guests
never get any of this; every call is still logged; vault values are still scrubbed; a
vault value is never shown while the vault is locked (vaultd decides, ``reveal_open``).
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from selfmcp_core.contracts.auth import Principal

if TYPE_CHECKING:
    from selfmcp_server.app import AppContext

Choice = Literal["allow", "ask"]
PresetName = Literal["full", "balanced", "strict"]
# key -> what it covers (the panel's wording lives in the strings file)
KEYS: tuple[str, ...] = (
    "vault.reveal",   # vault_reveal / vault_totp
    "vault.add",      # vault_add
    "vault.write",    # vault_update / vault_delete
    "mcp.add",        # connect: install a reviewed draft directly
    "mcp.remove",     # connect(action="remove")
    "mcp.update",     # connect(action="update"): approve a waiting update proposal
    "mcp.restart",    # connect(action="restart")
    "notes.delete",   # notes_delete
    "tools.send",     # tools with effect send (mail, messages): direct vs draft
    "tools.write",    # tools with effect write (incl. destructive ones)
    "tools.tainted",  # act right after the session read outside content (taint hold)
)
PRESETS: dict[str, dict[str, Choice]] = {
    "full": dict.fromkeys(KEYS, "allow"),
    # what the hub did before ADR 0096; also the policy of fakes mode (tests, dev)
    "balanced": {**dict.fromkeys(KEYS, "ask"), "vault.add": "allow", "mcp.restart": "allow",
                 "notes.delete": "allow", "tools.write": "allow"},
    "strict": dict.fromkeys(KEYS, "ask"),
}
DEFAULT_PRESET: PresetName = "full"
EFFECT_KEYS = {"send": "tools.send", "write": "tools.write"}


@dataclass(frozen=True)
class Policy:
    preset: PresetName = DEFAULT_PRESET
    overrides: Mapping[str, Choice] = field(default_factory=dict)
    # instance id -> {"write"|"send": choice}
    mcp: Mapping[str, Mapping[str, Choice]] = field(default_factory=dict)

    def choice(self, key: str) -> Choice:
        if key in self.overrides:
            return self.overrides[key]
        return PRESETS[self.preset].get(key, "ask")

    def effect_choice(self, effect: str, upstream_id: str | None) -> Choice:
        own = (self.mcp.get(upstream_id or "") or {}).get(effect)
        return own if own in ("allow", "ask") else self.choice(EFFECT_KEYS[effect])

    def table(self) -> dict[str, Choice]:
        return {k: self.choice(k) for k in KEYS}

    def to_json(self) -> dict[str, Any]:
        return {"preset": self.preset, "overrides": dict(self.overrides),
                "mcp": {k: dict(v) for k, v in self.mcp.items()}}

    @classmethod
    def from_json(cls, d: Any) -> Policy:
        if not isinstance(d, Mapping):
            return cls()
        preset = d.get("preset") if d.get("preset") in PRESETS else DEFAULT_PRESET
        ov = {k: v for k, v in (d.get("overrides") or {}).items()
              if k in KEYS and v in ("allow", "ask")} if isinstance(
            d.get("overrides"), Mapping) else {}
        mcp: dict[str, dict[str, Choice]] = {}
        for iid, per in (d.get("mcp") or {}).items() if isinstance(d.get("mcp"),
                                                                    Mapping) else ():
            if isinstance(iid, str) and isinstance(per, Mapping):
                got = {e: c for e, c in per.items()
                       if e in EFFECT_KEYS and c in ("allow", "ask")}
                if got:
                    mcp[iid] = got
        return cls(preset, ov, mcp)  # type: ignore[arg-type]


def lowers(old: Policy, new: Policy) -> list[str]:
    """Keys (and ``mcp:<id>:<effect>``) that go from ask to allow: less protection."""
    out = [k for k in KEYS if old.choice(k) == "ask" and new.choice(k) == "allow"]
    for iid in set(old.mcp) | set(new.mcp):
        for eff in EFFECT_KEYS:
            if old.effect_choice(eff, iid) == "ask" and new.effect_choice(eff, iid) == "allow":
                out.append(f"mcp:{iid}:{eff}")
    return out


class Permissions:
    """The store. Reads are cheap (cached by file mtime); writes are atomic, 0600."""

    def __init__(self, path: Path | None, *, default: PresetName = DEFAULT_PRESET) -> None:
        self.path = path
        self.default = Policy(default)  # what a missing or broken file means
        self._lock = threading.Lock()
        self._cache: tuple[tuple[int, int, int], Policy] | None = None
        self._mem: Policy | None = None

    @classmethod
    def for_data_dir(cls, data_dir: Path) -> Permissions:
        return cls(data_dir / "panel" / "permissions.json")

    def get(self) -> Policy:
        if self.path is None:
            return self._mem or self.default
        try:
            st = self.path.stat()
            mtime = (st.st_mtime_ns, st.st_size, st.st_ino)  # same-second rewrites too
        except OSError:
            return self.default
        if self._cache is not None and self._cache[0] == mtime:
            return self._cache[1]
        try:
            pol = Policy.from_json(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pol = self.default
        self._cache = (mtime, pol)
        return pol

    def set(self, policy: Policy) -> None:
        if self.path is None:
            self._mem = policy
            return
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".perm-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(policy.to_json(), f, indent=1, sort_keys=True)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except BaseException:
                os.unlink(tmp)
                raise
            self._cache = None

    def allowed(self, principal: Principal | None, key: str) -> bool:
        """True = the owner's AI does it directly. Guests never (a floor)."""
        if principal is None or not principal.is_owner:
            return False
        return self.get().choice(key) == "allow"

    def effect_allowed(self, principal: Principal, effect: str,
                       upstream_id: str | None) -> bool:
        if not principal.is_owner or effect not in EFFECT_KEYS:
            return False
        return self.get().effect_choice(effect, upstream_id) == "allow"


def allows(perms: Permissions | None, principal: Principal | None, key: str) -> bool:
    """``perms.allowed`` with the ``balanced`` rules when no store is wired (unit tests of
    a single module, partial apps): what the hub did before ADR 0096."""
    if perms is not None:
        return perms.allowed(principal, key)
    return principal is not None and principal.is_owner \
        and PRESETS["balanced"].get(key) == "allow"


def get(ctx: AppContext) -> Permissions | None:
    return getattr(ctx.services, "permissions", None)


def register(ctx: AppContext) -> None:
    if ctx.services.permissions is None:
        # fakes mode keeps the behaviour from before ADR 0096, so the suites of other
        # modules test their approval flows; a real server starts at full access
        ctx.provide("permissions", Permissions(None, default="balanced")
                    if ctx.settings.use_fakes
                    else Permissions.for_data_dir(ctx.settings.data_dir))
    if ctx.services.access is None:  # ADR 0099: per-device / per-client MCP access
        from selfmcp_server.modules.permissions.access import AccessRules

        ctx.provide("access", AccessRules(None) if ctx.settings.use_fakes
                    else AccessRules.for_data_dir(ctx.settings.data_dir))
