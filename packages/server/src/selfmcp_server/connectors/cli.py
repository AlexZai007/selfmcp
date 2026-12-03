"""``selfmcp connector ...``: owner-side review in M2a (panel screens arrive in M3).

Shell access on the server is the owner, so these commands are owner-channel actions.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Annotated, Any

import typer

from selfmcp_core.contracts.connectors import ConnectorError, UpdateProposal
from selfmcp_server.connectors.elicitation import setup_url
from selfmcp_server.connectors.export_cli import add_export_command
from selfmcp_server.connectors.module import ConnectorModule
from selfmcp_server.connectors.notify.cli import add_notify_commands
from selfmcp_server.connectors.registry import ReviewChoices

Source = Callable[[], AbstractAsyncContextManager[ConnectorModule]]


def _out(obj: Any) -> None:
    typer.echo(json.dumps(obj, indent=2, sort_keys=True, default=str))


REVIEWED_KEYS = ("title", "network", "effects", "tool_hints", "secrets", "run", "auth",
                 "events", "config", "help_hosts")


def update_view(u: UpdateProposal, current: Mapping[str, Any], *, full: bool) -> dict[str, Any]:
    """What an update changes, for the owner (ARCH §4.4, ADR 0020 #7)."""
    man = u.diff.get("manifest") if isinstance(u.diff.get("manifest"), Mapping) else None
    changed = list(man.get("changed_keys") or []) if man else []
    view: dict[str, Any] = {"id": str(u.id), "connector": u.connector_id,
                            "from": u.from_digest, "to": u.to_digest,
                            "artifact_changed": u.from_digest != u.to_digest,
                            "manifest_changed_keys": changed}
    if man and isinstance(man.get("new"), Mapping):
        new = man["new"]
        keys = [k for k in changed if full or k in REVIEWED_KEYS]
        view["changes"] = {k: {"old": current.get(k), "new": new.get(k)} for k in keys}
        old_egress = (current.get("network") or {}).get("egress") \
            if isinstance(current.get("network"), Mapping) else None
        new_egress = (new.get("network") or {}).get("egress") \
            if isinstance(new.get("network"), Mapping) else None
        if old_egress != new_egress:
            view["egress_change"] = {"old": old_egress, "new": new_egress}
    return view


def build_connector_cli(source: Source) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, help="Connectors: paste, review, approve, setup.")

    def run(fn: Callable[[ConnectorModule], Any]) -> Any:
        async def go() -> Any:
            async with source() as mod:
                return await fn(mod)
        try:
            return asyncio.run(go())
        except ConnectorError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc

    def review_of(mod: ConnectorModule) -> Any:
        if mod.review is None:
            raise ConnectorError("inference is not available in this build (WS-C1 missing)")
        return mod.review

    @app.command("paste")
    def paste(text: Annotated[str | None, typer.Argument(help="URL, command, JSON")] = None,
              file: Annotated[Path | None, typer.Option(help="Read the text from a file")]
              = None) -> None:
        """Owner paste: offline inference -> stored drafts (secrets go to new items)."""
        body = file.read_text(encoding="utf-8") if file else (text or sys.stdin.read())
        origin = f"config file {file.name}" if file else "panel paste"

        async def go(mod: ConnectorModule) -> None:
            drafts = await review_of(mod).paste(body, channel="owner", origin_label=origin)
            _out([review_of(mod).summary(d) for d in drafts])
        run(go)

    @app.command("review")
    def review(draft: str) -> None:
        """Open the review: runs the network probes (owner only) and prints the summary."""
        async def go(mod: ConnectorModule) -> None:
            d = await review_of(mod).review(draft, owner=True)
            _out(review_of(mod).summary(d))
        run(go)

    @app.command("approve")
    def approve(draft: str,
                ns: Annotated[str | None, typer.Option(help="Namespace, <= 12 chars")] = None,
                accept_effects: Annotated[bool, typer.Option(
                    help="Take the declared effects of a non-curated source")] = False,
                enable_hints: Annotated[bool, typer.Option(
                    help="Turn on tool hints proposed by a non-curated source")] = False,
                ) -> None:
        """Install a reviewed draft."""
        async def go(mod: ConnectorModule) -> None:
            inst = await review_of(mod).approve(
                draft, namespace=ns,
                choices=ReviewChoices(accept_effects=accept_effects, enable_hints=enable_hints))
            _out({"instance": inst.id, "state": inst.state, "trust": inst.trust,
                  "setup_url": setup_url(mod.base_url, inst.id)
                  if inst.state in ("needs_config", "authenticating") else None})
        run(go)

    @app.command("install")
    def install(
        manifest_file: Annotated[Path, typer.Argument(help="selfmcp.connector.yaml")],
        ns: Annotated[str | None, typer.Option(help="Namespace, <= 12 chars")] = None,
        config: Annotated[list[str] | None, typer.Option(
            help="KEY=VALUE (JSON values allowed), repeatable")] = None,
        secret: Annotated[list[str] | None, typer.Option(
            help="Input slot whose value is read from the next stdin line, repeatable")]
        = None,
        accept_effects: Annotated[bool, typer.Option(
            help="Take the declared effects of a non-curated source")] = False,
        enable_hints: Annotated[bool, typer.Option(
            help="Turn on tool hints proposed by a non-curated source")] = False,
    ) -> None:
        """Owner upload: install a connector from its manifest. A ``local`` source is read
        from the server's sources directory; the install checks its sha256 and the first build
        sets the approved pin (``<source>+lock:<sha>``, ADR 0032)."""
        import yaml

        from selfmcp_core.contracts.connectors import SourceOrigin

        raw = yaml.safe_load(manifest_file.read_text(encoding="utf-8"))
        cfg: dict[str, Any] = {}
        for pair in config or []:
            k, sep, v = pair.partition("=")
            if not sep or not k:
                raise typer.BadParameter(f"--config expects KEY=VALUE, got {pair!r}")
            try:
                cfg[k] = json.loads(v)
            except ValueError:
                cfg[k] = v
        values = {slot: sys.stdin.readline().rstrip("\n") for slot in secret or []}

        async def go(mod: ConnectorModule) -> None:
            if mod.parse_manifest is None:
                raise ConnectorError("manifest parser unavailable")
            manifest = mod.parse_manifest(raw)
            inst = await mod.registry.install(
                manifest, origin=SourceOrigin(kind="upload", digest=None, channel="owner"),
                namespace=ns, config=cfg,
                review=ReviewChoices(accept_effects=accept_effects, enable_hints=enable_hints))
            if values:
                for slot, value in values.items():
                    await mod.secrets.bind_input(inst.id, slot, value)
                if inst.state == "needs_config":
                    inst = await mod.registry.mark_configured(inst.id)
                elif inst.state == "running" and mod.runner is not None:
                    # optional slots: the service started without them; the new spec
                    # carries the secrets (start answers 409 -> restart). On-demand
                    # runners pick them up on the next call the same way.
                    await mod.runner.start(inst.id, run_mode="service")
            _out({"instance": inst.id, "state": inst.state, "trust": inst.trust,
                  "last_error": inst.last_error,
                  "setup_url": setup_url(mod.base_url, inst.id)
                  if inst.state in ("needs_config", "authenticating") else None})
        run(go)

    @app.command("rule-add")
    def rule_add(instance: str, event_type: str,
                 sink: Annotated[list[str] | None, typer.Option(
                     help="Also deliver to this enabled notify sink (instance id), "
                          "repeatable")] = None) -> None:
        """Notify the owner about one event type of one instance: always the server log,
        plus every ``--sink`` instance (it must be able to deliver notifications)."""
        async def go(mod: ConnectorModule) -> None:
            sinks = ["log"]
            for target in sink or []:
                if mod.notify is None:
                    raise ConnectorError("notify sinks are not available in this build")
                sinks.append(await mod.notify.rule_sink(target))
            rule = await mod.rules.add(instance, event_type, sinks=tuple(sinks))
            _out({"rule": str(rule.id), "instance": instance, "type": event_type,
                  "sinks": list(rule.sinks)})
        run(go)

    @app.command("list")
    def list_() -> None:
        async def go(mod: ConnectorModule) -> None:
            _out([{"instance": i.id, "connector": i.connector_id, "ns": i.ns,
                   "title": i.title, "state": i.state, "trust": i.trust,
                   "account": i.account_label, "last_error": i.last_error}
                  for i in await mod.registry.instances()])
        run(go)

    @app.command("updates")
    def updates() -> None:
        """Pending update proposals with what each one changes."""
        async def go(mod: ConnectorModule) -> None:
            out = []
            for u in await mod.registry.store.updates(status="pending"):
                conn = await mod.registry.connector(u.connector_id)
                out.append(update_view(u, conn.manifest_json if conn else {}, full=False))
            _out(out)
        run(go)

    @app.command("update-show")
    def update_show(update_id: str) -> None:
        """Old and new values of every reviewed key (egress, effects, hints, secrets, run,
        auth, title) plus the artifact digests. Read this before approve-update."""
        async def go(mod: ConnectorModule) -> None:
            u = await mod.registry.store.get_update(uuid.UUID(update_id))
            if u is None:
                raise ConnectorError("no update proposal with that id")
            conn = await mod.registry.connector(u.connector_id)
            _out(update_view(u, conn.manifest_json if conn else {}, full=True))
        run(go)

    @app.command("retry-install")
    def retry_install(instance: str) -> None:
        """Build a held instance again (failed install or artifact differing from the pin)."""
        async def go(mod: ConnectorModule) -> None:
            inst = await mod.registry.retry_install(instance)
            _out({"instance": inst.id, "state": inst.state, "last_error": inst.last_error})
        run(go)

    @app.command("approve-update")
    def approve_update(update_id: str, reject: bool = False) -> None:
        async def go(mod: ConnectorModule) -> None:
            p = await mod.registry.decide_update(uuid.UUID(update_id), approve=not reject)
            _out({"id": str(p.id), "status": p.status})
        run(go)

    @app.command("remove")
    def remove(instance: str) -> None:
        """Stop, copy volumes to server trash (verified), unbind secrets."""
        async def go(mod: ConnectorModule) -> None:
            await mod.registry.remove(instance)
            _out({"instance": instance, "state": "removed"})
        run(go)

    def notify_of(mod: ConnectorModule) -> Any:
        if mod.notify is None:
            raise ConnectorError("notify sinks are not available in this build")
        return mod.notify

    add_notify_commands(app, lambda fn: run(lambda mod: fn(notify_of(mod))), _out)
    add_export_command(app, run)  # ``export <id> --server-json`` (M2b WS-Export)
    return app
