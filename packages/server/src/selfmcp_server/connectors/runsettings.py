"""Run settings of one installed MCP (ADR 0100): args, env (plain or in the vault), config
files, copies and the data folder. Everything a local client config can set, editable
after install from the panel and by the owner's AI.

``RunSettings`` works on a ``ConnectorService``: the settings live in the instance config
(``runconf.RUN_KEY``, never a secret value), secret env values and secret files in the
vault bound to the instance (``secret_sink.bind_input``), and every change restarts the
MCP. Errors are ``ConnectorError`` with plain text (what is wrong, what to do).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from selfmcp_core.connectors import runconf as RC
from selfmcp_core.connectors.secretscan import is_secret
from selfmcp_core.contracts.connectors import ConnectorError, InstanceRecord
from selfmcp_core.scrub import default_scrubber

if TYPE_CHECKING:
    from selfmcp_server.connectors.registry import ConnectorService

UNSET: Any = object()


@dataclass
class Change:
    """One edit. ``args``: a new argument list (``UNSET`` keeps it, ``None`` = back to the
    package's own). ``env``: name -> value (a secret-looking value or name goes to the
    vault unless ``plain_env`` lists it; ``secret_env`` always goes there). ``files``:
    {path, content, secret?}; a file holding secrets always goes to the vault."""

    args: Any = UNSET
    env: Mapping[str, str] = field(default_factory=dict)
    secret_env: Mapping[str, str] = field(default_factory=dict)
    plain_env: Sequence[str] = ()
    remove_env: Sequence[str] = ()
    files: Sequence[Mapping[str, Any]] = ()
    remove_files: Sequence[str] = ()

    @property
    def empty(self) -> bool:
        return (self.args is UNSET and not self.env and not self.secret_env
                and not self.remove_env and not self.files and not self.remove_files)

    def summary(self) -> dict[str, Any]:
        """For the audit trail: names and paths only, never a value or content."""
        return {"args": "changed" if self.args is not UNSET else None,
                "env": sorted({*self.env, *self.secret_env}),
                "remove_env": sorted(self.remove_env),
                "files": sorted(str(f.get("path")) for f in self.files),
                "remove_files": sorted(self.remove_files)}


def parse_change(opts: Mapping[str, Any]) -> Change:
    """A change from loose input (the AI's ``connect`` options or a form)."""
    def str_map(v: Any, what: str) -> dict[str, str]:
        if v is None:
            return {}
        if not isinstance(v, Mapping) or not all(isinstance(x, str | int | float | bool)
                                                 for x in v.values()):
            raise ConnectorError(f"{what} must be an object of NAME: value.")
        return {str(k): str(x) for k, x in v.items()}

    def str_list(v: Any, what: str) -> list[str]:
        if v is None:
            return []
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ConnectorError(f"{what} must be a list of strings.")
        return list(v)

    args: Any = UNSET
    if "args" in opts and opts["args"] is not None:
        args = None if opts["args"] == "default" else str_list(opts["args"], "args")
    files = opts.get("files") or []
    if not isinstance(files, list) or not all(isinstance(f, Mapping) for f in files):
        raise ConnectorError("files must be a list of {path, content}.")
    return Change(args=args, env=str_map(opts.get("env"), "env"),
                  secret_env=str_map(opts.get("secret_env"), "secret_env"),
                  plain_env=str_list(opts.get("plain_env"), "plain_env"),
                  remove_env=str_list(opts.get("remove_env"), "remove_env"),
                  files=files, remove_files=str_list(opts.get("remove_files"),
                                                     "remove_files"))


class RunSettings:
    def __init__(self, registry: ConnectorService) -> None:
        self.reg = registry

    # ---- reads
    async def conf(self, instance_id: str) -> RC.RunConf:
        inst = await self.reg.instance(instance_id)
        return RC.from_config(inst.config if inst else None)

    async def view(self, instance_id: str) -> dict[str, Any]:
        """What the MCP page shows: args in use, env (plain values, vault names), files
        (plain content, secret ones without it) and which vault values are set."""
        inst = await self.reg._inst(instance_id)
        conn = await self.reg._conn(inst.connector_id)
        mj = conn.manifest_json
        conf = RC.from_config(inst.config)
        ep = mj.get("entrypoint") or {}
        bound = await self.reg.bound_slots(instance_id)
        return {
            "args": list(conf.args) if conf.args is not None else list(ep.get("args") or []),
            "args_own": conf.args is not None,
            "env": dict(conf.env),
            "manifest_env": {str(k): str(v) for k, v in (ep.get("env") or {}).items()},
            "secret_env": {k: (s in bound) for k, s in conf.secret_env.items()},
            "files": [{"path": f.path, "secret": f.secret, "content": f.content,
                       "set": (f.slot or RC.file_slot(f.path)) in bound if f.secret
                       else bool(f.content)} for f in conf.files],
            "runner": conn.source_kind != "remote",
        }

    # ---- edits
    async def apply(self, instance_id: str, change: Change, *, actor: str = "owner",
                    restart: bool = True) -> InstanceRecord:
        inst = await self.reg._inst(instance_id)
        if inst.state == "removed":
            raise ConnectorError(f"{inst.ns} was removed; add it again first.")
        conn = await self.reg._conn(inst.connector_id)
        if conn.source_kind == "remote" and (change.files or change.args is not UNSET
                                             or change.env or change.secret_env):
            raise ConnectorError("This MCP runs on another server (a URL): it has no "
                                 "command, args, env or files to set here. Change its "
                                 "headers by pasting its entry again.")
        conf = RC.from_config(inst.config)
        try:
            new, values, scrub = self._merge(conf, change)
        except RC.RunConfError as exc:
            raise ConnectorError(str(exc)) from None
        for v in scrub:
            default_scrubber.add_secret(v)  # before anything can log them
        sink = self.reg.secret_sink
        if values and (sink is None or not hasattr(sink, "bind_input")):
            raise ConnectorError("This server has no vault for MCP secrets; secret values "
                                 "and files cannot be stored.")
        await self.reg.store.update_instance(
            instance_id, config={**inst.config, RC.RUN_KEY: new.to_config()})
        for slot, value in values.items():
            await sink.bind_input(instance_id, slot, value)  # type: ignore[union-attr]
        await self.reg.store.audit(actor=actor, action="instance.run_settings",
                                   connector_id=inst.connector_id, upstream_id=instance_id,
                                   detail=change.summary())
        if not restart:
            return await self.reg._inst(instance_id)
        return await self._restart(instance_id, actor)

    async def bind_file_refs(self, instance_id: str, refs: Mapping[str, str],
                             items: Any) -> InstanceRecord:
        """Secret files already in the vault (owner items from a paste): add them as this
        copy's files and bind the items to their slots."""
        if items is None:
            raise ConnectorError("This server has no vault for MCP secrets.")
        inst = await self.reg._inst(instance_id)
        conf = RC.from_config(inst.config)
        files = {f.path: f for f in conf.files}
        for path in refs:
            p = RC.check_path(path)
            files[p] = RC.RunFile(path=p, secret=True, slot=RC.file_slot(p))
        new = RC.RunConf(args=conf.args, env=conf.env, secret_env=conf.secret_env,
                         files=tuple(sorted(files.values(), key=lambda x: x.path)))
        await self.reg.store.update_instance(
            instance_id, config={**inst.config, RC.RUN_KEY: new.to_config()})
        for path, ref in refs.items():
            await items.bind_existing(instance_id, RC.file_slot(RC.check_path(path)), ref)
        return await self.reg._inst(instance_id)

    async def _restart(self, instance_id: str, actor: str) -> InstanceRecord:
        """The MCP picks up new settings: an on-demand one that is idle just starts with
        them on the next call (a running one is stopped first), others restart."""
        inst = await self.reg._inst(instance_id)
        if inst.state == "needs_config":
            return await self.reg.mark_configured(instance_id)
        if inst.state == "ready":
            if self.reg.orchestrator is not None:
                await self.reg.orchestrator.stop(instance_id)
            return inst
        if inst.state in ("running", "degraded", "error"):
            return await self.reg.restart(instance_id, actor=actor)
        return inst

    def _merge(self, conf: RC.RunConf, ch: Change
               ) -> tuple[RC.RunConf, dict[str, str], list[str]]:
        """New settings, vault values to bind (slot -> value), values to scrub."""
        values: dict[str, str] = {}
        scrub: list[str] = []
        args = conf.args
        if ch.args is not UNSET:
            if ch.args is not None and len(ch.args) > RC.MAX_ARGS:
                raise RC.RunConfError(f"At most {RC.MAX_ARGS} arguments.")
            args = None if ch.args is None else tuple(str(a) for a in ch.args)
        env, senv = dict(conf.env), dict(conf.secret_env)
        for name in ch.remove_env:
            env.pop(name, None)
            senv.pop(name, None)
        for name, value in {**ch.env, **ch.secret_env}.items():
            RC.check_env_name(name)
            secret = name in ch.secret_env or (name not in ch.plain_env
                                               and is_secret(name, value))
            if secret:
                if not value:
                    raise RC.RunConfError(f"{name}: the secret value is empty.")
                slot = senv.get(name) or RC.env_slot(name)
                senv[name] = slot
                env.pop(name, None)
                values[slot] = value
                scrub.append(value)
            else:
                env[name] = value
                senv.pop(name, None)
        if len(env) + len(senv) > RC.MAX_ENV:
            raise RC.RunConfError(f"At most {RC.MAX_ENV} environment variables.")
        files = {f.path: f for f in conf.files}
        for path in ch.remove_files:
            files.pop(RC.check_path(path), None)
        for f in ch.files:
            path = RC.check_path(str(f.get("path") or ""))
            raw = f.get("content")
            content = RC.check_content(path, raw if isinstance(raw, str) else "")
            if not content.strip():
                raise RC.RunConfError(f"{path} is empty: paste or upload its content.")
            found = RC.secret_values_in(content)
            secret = bool(f.get("secret")) or bool(found)
            if secret:
                slot = RC.file_slot(path)
                files[path] = RC.RunFile(path=path, secret=True, slot=slot)
                values[slot] = content
                scrub += found
            else:
                files[path] = RC.RunFile(path=path, content=content)
        if len(files) > RC.MAX_FILES:
            raise RC.RunConfError(f"At most {RC.MAX_FILES} files per MCP.")
        slots = [f.slot for f in files.values() if f.secret]
        if len(set(slots)) != len(slots):
            raise RC.RunConfError("Two files map to the same vault slot; give them "
                                  "different names.")
        return (RC.RunConf(args=args, env=env, secret_env=senv,
                           files=tuple(sorted(files.values(), key=lambda x: x.path))),
                values, scrub)

    # ---- copies
    async def copy(self, instance_id: str, namespace: str, *, change: Change | None = None,
                   actor: str = "owner") -> InstanceRecord:
        """Another copy of the same MCP (one per account): same package and settings,
        its own name, tools, data folder and vault values. Plain settings are copied;
        secret values and secret files are listed but empty until set (``change`` gives
        this copy's own)."""
        inst = await self.reg._inst(instance_id)
        conn = await self.reg._conn(inst.connector_id)
        if conn.manifest_json.get("instances", "single") != "multiple":
            from selfmcp_core.contracts.connectors import ConnectorRecord
            from selfmcp_server.connectors.registry import _asdict, manifest_hash

            mj = {**conn.manifest_json, "instances": "multiple"}
            await self.reg.store.put_connector(ConnectorRecord(**{
                **_asdict(conn), "manifest_json": mj, "manifest_hash": manifest_hash(mj)}))
            await self.reg.store.audit(actor=actor, action="connector.multiple",
                                       connector_id=conn.id, detail={"from": instance_id})
        base = RC.from_config(inst.config)  # vault values are per copy: not bound here
        cfg = {k: v for k, v in inst.config.items() if k != RC.RUN_KEY}
        if not base.empty:
            cfg[RC.RUN_KEY] = base.to_config()
        new = await self.reg.add_instance(conn.id, namespace=namespace, config=cfg,
                                          actor=actor)
        await self.reg.store.audit(actor=actor, action="instance.copied",
                                   connector_id=conn.id, upstream_id=new.id,
                                   detail={"from": instance_id})
        if change is not None and not change.empty:
            new = await self.apply(new.id, change, actor=actor)
        return new

    def missing(self, conf: RC.RunConf, bound: frozenset[str]) -> list[str]:
        """Settings this copy still needs a value for (names and paths)."""
        out = [k for k, s in conf.secret_env.items() if s not in bound]
        out += [f.path for f in conf.files if f.secret and (f.slot or RC.file_slot(f.path))
                not in bound]
        return out

    # ---- data folder
    async def data_usage(self, instance_id: str) -> int | None:
        fn = getattr(self.reg.orchestrator, "data_usage", None)
        if fn is None:
            return None
        try:
            return int(await fn(instance_id))
        except Exception:
            return None

    async def clear_data(self, instance_id: str, *, actor: str = "owner") -> str | None:
        """Move the data folder to the server trash (verified copy) and start empty."""
        inst = await self.reg._inst(instance_id)
        fn = getattr(self.reg.orchestrator, "clear_data", None)
        if fn is None:
            raise ConnectorError("This server runs no MCP packages, so there is no data "
                                 "folder to clear.")
        trash = await fn(instance_id)
        await self.reg.store.audit(actor=actor, action="instance.data_cleared",
                                   connector_id=inst.connector_id, upstream_id=instance_id,
                                   detail={"trash": trash})
        await self._restart(instance_id, actor)
        return trash  # type: ignore[no-any-return]


__all__ = ["UNSET", "Change", "RunSettings", "parse_change"]
