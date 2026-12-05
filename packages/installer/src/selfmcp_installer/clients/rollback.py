"""``selfmcp-install rollback-clients`` (ARCH §13.8): put the migrated entries back.

For each client the installer rewrote: the removed entries come back from the redacted
backup, with every ``«moved to vault:<k>»`` filled from the vault (``HubApi.read_secret``,
owner session); then ``self`` is removed. An entry that still holds ``«redacted»`` (its
value never reached the vault) is not written and is reported instead, so a rollback never
writes a placeholder where a secret was. Claude Code goes through ``claude mcp add-json``
/ ``claude mcp remove`` when the CLI exists; otherwise, like Claude Desktop, it must be
closed first. The claude.ai custom connector is removed by the owner (reported).

A client is reset only when every removed entry came back or cannot ever come back (no
copy in the backup: reported). If an entry failed for a reason a retry can fix (vault
locked or unreachable, the CLI failed, the file is missing), the client keeps ``self``
and its record keeps the names still to restore, so ``rollback-clients`` can simply run
again.

Nothing is deleted: entries are added back, and ``self`` is an entry the installer added.
Known limit: ``claude mcp add-json`` takes the restored entry (with its secrets) as an
argument, visible to other local users in the process list while it runs (ADR 0066).
"""

from __future__ import annotations

import functools
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from selfmcp_installer.clients import configs as C
from selfmcp_installer.clients.backup import (
    fill,
    has_redacted,
    load_backup,
    load_full,
    markers,
)
from selfmcp_installer.clients.system import CommandRunner, ProcessProbe
from selfmcp_installer.contracts.state import ClientRewrite, InstallState
from selfmcp_installer.contracts.types import ClientId
from selfmcp_installer.device.hub import HubApi, HubError, OwnerSession

_FMT: Mapping[ClientId, C.ConfigFormat] = {"claude_code": "json", "claude_desktop": "json",
                                           "cursor": "json", "codex": "toml",
                                           "opencode": "json"}


@dataclass
class RollbackReport:
    restored: dict[str, list[str]] = field(default_factory=dict)  # client -> names
    self_removed: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # plain lines for the owner

    @property
    def ok(self) -> bool:
        return not self.problems


def _put(data: Any, *, cf: C.ConfigFile, name: str, body: Mapping[str, Any]) -> None:
    import tomlkit

    if cf.fmt == "toml":
        servers = data.get("mcp_servers")
        if servers is None:
            servers = tomlkit.table(is_super_table=True)
            data["mcp_servers"] = servers
        if name not in servers:
            t = tomlkit.table()
            for k, v in body.items():
                t[k] = v
            servers[name] = t
    else:
        data.setdefault(C.servers_key(cf), {}).setdefault(name, dict(body))


def _restore_old_self(client: ClientId, folder: Path, exe: str | None,
                      runner: CommandRunner) -> None:
    """A ``self`` the installer replaced (an older server, ADR 0103) comes back from
    the full copy once the new one is gone."""
    for bpath in _backups(folder, client):
        old = load_full(bpath).get(C.SELF)
        if not isinstance(old, Mapping):
            continue
        b = load_backup(bpath)
        if exe:
            runner.run([exe, "mcp", "add-json", "--scope", "user", C.SELF,
                        json.dumps(dict(old))])
            return
        cf = C.ConfigFile(client, Path(b.config_path), _FMT[client], "backup", "user")
        if cf.path.exists():
            C.edit(cf, functools.partial(_put, cf=cf, name=C.SELF, body=dict(old)))


def _backups(folder: Path, client: str) -> list[Path]:
    return sorted(p for p in folder.glob(f"{client}-*.json")
                  if not p.name.endswith(".full.json"))


async def rollback_clients(state: InstallState, *, hub: HubApi, owner: OwnerSession,
                           runner: CommandRunner, probe: ProcessProbe
                           ) -> tuple[InstallState, RollbackReport]:
    rep = RollbackReport()
    new_recs: list[ClientRewrite] = []
    for rec in state.clients:
        client = rec.client
        if not rec.backup_dir:
            new_recs.append(rec)
            continue
        folder = Path(rec.backup_dir)
        backups = _backups(folder, client)
        exe = runner.which("claude") if client == "claude_code" else None
        if (client == "claude_desktop" or (client == "claude_code" and not exe)) \
                and probe.running(client):
            rep.problems.append(f"{client}: close it completely and run rollback-clients "
                                "again")
            new_recs.append(rec)
            continue
        restored: list[str] = []
        refused: set[str] = set()
        in_backup: set[str] = set()
        for bpath in backups:
            b = load_backup(bpath)
            full_copy = load_full(bpath)
            cf = C.ConfigFile(client, Path(b.config_path), _FMT[client], "backup",
                              "user")
            for name in rec.removed:
                if name not in b.entries:
                    continue
                in_backup.add(name)
                body = b.body(name)
                if isinstance(full_copy.get(name), Mapping):
                    full = dict(full_copy[name])  # the entry as it was (ADR 0103)
                else:
                    try:
                        values = {k: (await hub.read_secret(owner, b.refs[k]))
                                  .get_secret_value() for k in sorted(markers(body))}
                    except (HubError, KeyError):
                        rep.problems.append(f"{client}/{name}: a secret could not be read "
                                            "from the vault; run rollback-clients again "
                                            "once the vault is unlocked")
                        refused.add(name)
                        continue
                    full = fill(body, values)
                if has_redacted(full):
                    rep.problems.append(f"{client}/{name}: the backup has no copy of one "
                                        "value; restore this entry by hand")
                    continue  # permanent: a second run cannot do better
                if exe:
                    r = runner.run([exe, "mcp", "add-json", "--scope", "user", name,
                                    json.dumps(full)])
                    if not r.ok and "already exists" not in r.stderr + r.stdout:
                        rep.problems.append(f"{client}/{name}: claude mcp add-json failed")
                        refused.add(name)
                        continue
                elif cf.path.exists():
                    C.edit(cf, functools.partial(_put, cf=cf, name=name, body=full))
                else:
                    rep.problems.append(f"{client}: {cf.path.name} no longer exists")
                    refused.update(n for n in rec.removed if n in b.entries)
                    break
                restored.append(name)
        for name in rec.removed:
            if name not in in_backup:
                rep.problems.append(f"{client}/{name}: not in the backup; nothing to "
                                    "restore")
        rep.restored[client] = restored
        # a name refused in one file stays even if another file took it (re-adding is a
        # no-op where it is already back)
        remaining = tuple(n for n in rec.removed if n in refused)
        if remaining:  # keep self and what is left, so a second run can finish
            new_recs.append(rec.model_copy(update={"removed": remaining}))
            continue
        if client == "claude_desktop":
            if rec.self_added:
                rep.problems.append("claude.ai: remove the custom connector self in "
                                    "Settings > Connectors")
        elif rec.self_added:
            if exe:
                runner.run([exe, "mcp", "remove", "--scope", "user", C.SELF])
            else:
                for path in rec.config_paths or (rec.config_path,):
                    cf0 = C.ConfigFile(client, Path(path), _FMT[client], "state", "user")
                    if cf0.path.exists() and C.has_self(cf0):
                        C.edit(cf0, functools.partial(C.remove_self, cf=cf0))
            _restore_old_self(client, folder, exe, runner)
            rep.self_removed.append(client)
        new_recs.append(ClientRewrite(client=client, config_path=rec.config_path,
                                      config_paths=rec.config_paths,
                                      backup_dir=rec.backup_dir, kept=rec.kept))
    state = state.touch(clients=tuple(new_recs))
    if rep.ok:
        state = state.with_phase("clients", status="pending", message=None)
    return state, rep
