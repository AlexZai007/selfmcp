"""The ``connectors`` service slot: what the MCP front and tiering consume (F6, F12).

``ConnectorFront`` implements ``contracts.connectors.ConnectService`` (``connect``) and
``ColdStartHintSource`` (``cold_start_hints``) on top of one ``ConnectorModule``:

* ``connect(text)`` from a model: a name of an existing instance -> "connected" or its
  setup link; anything else -> offline inference on the **model channel** (secrets in the
  text are dropped, zero outbound requests) -> a review draft. Nothing is installed. The
  reply is core-templated and never repeats the pasted text.
* ``cold_start_hints()``: ``tool_hints.<tool>.cold_start_pin`` of every serving instance,
  with the connector's derived trust (tiering honours first_party/curated only).
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from selfmcp_core.contracts.auth import Principal
from selfmcp_core.contracts.connectors import (
    ColdStartHint,
    ConnectorError,
    ConnectOutcome,
    QuotaExceeded,
    is_reserved_tool,
)
from selfmcp_core.contracts.dispatch import UpstreamHealth
from selfmcp_core.contracts.types import InputChannel
from selfmcp_server.connectors.elicitation import setup_url
from selfmcp_server.connectors.registry import NEVER_INSTALLED_TEXT, NO_RUNTIME_TEXT
from selfmcp_server.connectors.states import NEEDS_OWNER, SERVING

if TYPE_CHECKING:
    from selfmcp_server.connectors.module import ConnectorModule

_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")

_OUTCOME_TEXT = {
    "device_capability": ("unsupported", "This is a program that runs on the owner's "
                          "computer, not on the server. It is added from that device."),
    "superseded": ("unsupported", "A built-in connector already covers this. Ask the owner "
                   "to connect that one instead."),
    "unsupported": ("unsupported", "Not recognized, nothing was created. Send the MCP's "
                    "whole client config entry in one call instead: for a remote MCP the URL "
                    "with its headers ({\"url\": ..., \"headers\": {...}}), for a local one "
                    "the command with args and env ({\"command\": \"npx\", \"args\": [...], "
                    "\"env\": {...}}), or `KEY=value npx -y package`."),
    "rejected": ("refused", "This input was refused (for example a shell command or a "
                 "privileged container option)."),
    "no_runtime": ("unsupported", NO_RUNTIME_TEXT),
}


# Detected kinds with their own wording, whatever the outcome (F-review #7: a DSN read as
# "a program on the owner's computer").
_DETECTED_TEXT = {
    "connection_string": ("unsupported", "This is the address of a database or service (a "
                          "connection string), not a connector, and nothing of it was kept. "
                          "The owner connects a connector for that service and enters the "
                          "address on its setup page."),
}


class ConnectorFront:
    def __init__(self, mod: ConnectorModule) -> None:
        self.mod = mod

    # ---- ConnectService
    def _allowed(self, principal: Principal, key: str) -> bool:
        """The owner's setting says "allow" and this connection may manage connectors
        (scope ``connectors:write``, part of ``mcp``): a read-only client never can."""
        from selfmcp_core.contracts.scopes import expand
        from selfmcp_server.modules.permissions import allows

        return allows(self.mod.permissions, principal, key) \
            and "connectors:write" in expand(principal.scopes)

    async def manage(self, text: str, *, principal: Principal, action: str,
                     options: dict[str, Any] | None = None) -> ConnectOutcome:
        """``connect(action=remove|restart|update)`` from the owner's AI (ADR 0096): done
        at once when the owner's permissions allow it, else an approval link. Guests
        never get here (the front refuses them first, and so does this)."""
        if not principal.is_owner:
            return ConnectOutcome("refused", "connect is not available on this connection.")
        reg, name = self.mod.registry, text.strip()
        inst = next((i for i in await reg.instances() if i.state != "removed"
                     and name in (i.ns, i.connector_id, i.id)), None) \
            if _NAME.match(name) else None
        if inst is None:
            return ConnectOutcome("refused", "No installed service by that name. See "
                                  "status() for the list.")
        base = self.mod.base_url.rstrip("/")
        page = f"{base}/panel/mcp/{inst.id}"
        actor = f"owner-ai:{principal.client_label}"[:80]
        key = {"remove": "mcp.remove", "restart": "mcp.restart", "update": "mcp.update",
               "set_network": "mcp.update", "set_secret": "mcp.update",
               "configure": "mcp.update", "clear_data": "mcp.update",
               "copy": "mcp.add"}[action]
        allowed = self._allowed(principal, key)
        opts = options or {}
        if action in ("configure", "copy", "clear_data"):
            return await self._run_settings(inst, action, opts, allowed=allowed, page=page,
                                            actor=actor)
        if action in ("set_network", "set_secret"):
            return await self._configure(inst, action, opts, allowed=allowed, page=page,
                                         actor=actor)
        if action == "remove":
            if allowed:
                await reg.remove(inst.id, actor=actor)
                return ConnectOutcome("done", f"'{inst.ns}' was removed. Its secrets stay "
                                      "in the owner's vault; it can be added again later.",
                                      service=inst.ns)
            reqs = self.mod.owner_requests
            if reqs is None:
                return ConnectOutcome("approval", "Removing needs the owner: they remove "
                                      "it in the panel.", link=page, service=inst.ns)
            req = reqs.create("connector.remove", {"instance": inst.id, "title": inst.title,
                                                   "client": principal.client_label})
            return ConnectOutcome("approval", f"Removing '{inst.ns}' needs the owner's "
                                  "approval. Nothing changes until they approve.",
                                  link=f"{base}/i/{req.id}", service=inst.ns)
        if action == "restart":
            if not allowed:
                return ConnectOutcome("approval", f"Restarting '{inst.ns}' is up to the "
                                      "owner: they press Restart on its panel page.",
                                      link=page, service=inst.ns)
            got = await reg.restart(inst.id, actor=actor)
            return ConnectOutcome("done", f"'{inst.ns}' was restarted ({got.state}).",
                                  service=inst.ns)
        pending = [u for u in await reg.store.updates(connector_id=inst.connector_id)
                   if u.status == "pending"]
        if not pending:
            return ConnectOutcome("done", f"No update is waiting for '{inst.ns}'.",
                                  service=inst.ns)
        if not allowed:
            return ConnectOutcome("approval", f"An update for '{inst.ns}' waits for the "
                                  "owner's approval in the panel Inbox.",
                                  link=f"{base}/panel/inbox", service=inst.ns)
        await reg.decide_update(pending[-1].id, approve=True, actor=actor)
        return ConnectOutcome("done", f"The update for '{inst.ns}' was applied.",
                              service=inst.ns)

    async def _run_settings(self, inst: Any, action: str, opts: dict[str, Any], *,
                            allowed: bool, page: str, actor: str) -> ConnectOutcome:
        """ADR 0100: args, env (plain or vault), config files, another copy, the data
        folder. Values are scrubbed before anything else sees them."""
        from selfmcp_core.connectors.runconf import secret_values_in
        from selfmcp_core.scrub import default_scrubber
        from selfmcp_server.connectors.runsettings import parse_change

        for f in opts.get("files") or []:
            if isinstance(f, dict) and isinstance(f.get("content"), str):
                for v in secret_values_in(f["content"]):
                    default_scrubber.add_secret(v)
        for k in ("secret_env", "env"):
            if isinstance(opts.get(k), dict):
                for v in opts[k].values():
                    if k == "secret_env" and isinstance(v, str) and v:
                        default_scrubber.add_secret(v)
        if not allowed:
            return ConnectOutcome("approval", f"Changing '{inst.ns}' is up to the owner "
                                  "(Permissions). They change it on its panel page; what "
                                  "you were given was not stored.", link=page,
                                  service=inst.ns)
        rs = self.mod.run_settings
        try:
            if action == "clear_data":
                trash = await rs.clear_data(inst.id, actor=actor)
                where = f" (moved to the server trash: {trash})" if trash else ""
                return ConnectOutcome("done", f"The data folder of '{inst.ns}' was cleared"
                                      f"{where}; it starts empty.", service=inst.ns)
            change = parse_change(opts)
            if action == "copy":
                ns = str(opts.get("name") or "").strip().lower()
                got = await rs.copy(inst.id, ns, change=change, actor=actor)
                missing = rs.missing(await rs.conf(got.id),
                                     await self.mod.registry.bound_slots(got.id))
                need = (" It still needs: " + ", ".join(missing) + " (pass them with "
                        "action=configure).") if missing else ""
                if not missing and self.mod.hub is not None:
                    # list the copy's tools now, so its first call finds them (the hub
                    # would do it within seconds anyway)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(
                            self.mod.hub.connector_changed(got.connector_id), 90)
                return ConnectOutcome("done", f"Added '{got.ns}', another copy of "
                                      f"'{inst.ns}' ({got.state}). Its tools are under "
                                      f"upstream=\"{got.ns}\".{need}", service=got.ns)
            if change.empty:
                return ConnectOutcome("refused", "configure needs at least one of args, "
                                      "env, secret_env, files, remove_env, remove_files.")
            got = await rs.apply(inst.id, change, actor=actor)
        except ConnectorError as exc:
            return ConnectOutcome("refused", f"Not changed: {str(exc)[:300]}")
        err = f" Last problem: {got.last_error}" if got.state == "error" and got.last_error \
            else ""
        return ConnectOutcome("done", f"Saved for '{inst.ns}'; it restarts with the new "
                              f"settings ({got.state}).{err}", service=inst.ns)

    async def _configure(self, inst: Any, action: str, opts: dict[str, Any], *,
                         allowed: bool, page: str, actor: str) -> ConnectOutcome:
        """Network access or an environment-variable secret of an installed MCP."""
        from selfmcp_core.scrub import default_scrubber

        reg = self.mod.registry
        if action == "set_secret":
            env, value = str(opts.get("env") or ""), opts.get("value")
            if not isinstance(value, str) or not value:
                return ConnectOutcome("refused", "set_secret needs env (the variable name) "
                                      "and value.")
            default_scrubber.add_secret(value)  # before anything can log it
            if not allowed:
                return ConnectOutcome("approval", f"Changing secrets of '{inst.ns}' is up "
                                      "to the owner: they set it on the service's panel page. "
                                      "The value you were given was not stored.",
                                      link=page, service=inst.ns)
            try:
                slot = await reg.add_env_secret(inst.id, env, actor=actor)
                await self.mod.secrets.bind_input(inst.id, slot, value)
                now = await reg.instance(inst.id)
                got = await reg.mark_configured(inst.id) if (
                    now is not None and now.state == "needs_config") \
                    else await reg.restart(inst.id, actor=actor)
            except ConnectorError as exc:
                return ConnectOutcome("refused", f"Not changed: {str(exc)[:200]}")
            return ConnectOutcome("done", f"Stored {env} for '{inst.ns}' in the vault and "
                                  f"restarted it ({got.state}).", service=inst.ns)
        egress = str(opts.get("egress") or "")
        hosts = opts.get("hosts") or []
        if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
            return ConnectOutcome("refused", "hosts must be a list of host names.")
        if not allowed:
            return ConnectOutcome("approval", f"Network access of '{inst.ns}' is changed "
                                  "by the owner on the service's panel page.",
                                  link=page, service=inst.ns)
        try:
            got = await reg.set_network(inst.id, egress=egress, hosts=hosts, actor=actor)
        except ConnectorError as exc:
            return ConnectOutcome("refused", f"Not changed: {str(exc)[:200]}")
        return ConnectOutcome("done", f"Network access of '{inst.ns}' is now {egress} and "
                              f"it was restarted ({got.state}).", service=inst.ns)

    async def connect(self, text: str, *, principal: Principal, reason: str | None,
                      channel: InputChannel,
                      files: Sequence[Any] = ()) -> ConnectOutcome:
        if not principal.is_owner:
            return ConnectOutcome("refused", "connect is not available on this connection.")
        existing = await self._existing(text.strip())
        if existing is not None:
            return existing
        review = self.mod.review
        if review is None:
            return ConnectOutcome("unsupported", "Connecting new services is not enabled on "
                                  "this server.")
        direct = channel == "model" and self._allowed(principal, "mcp.add")
        try:
            drafts = await review.paste(text, channel=channel, principal=principal,
                                        keep_values=direct, files=[
                                            f for f in files if isinstance(f, dict)])
        except QuotaExceeded as exc:
            return ConnectOutcome("refused", str(exc))
        except ConnectorError:
            return ConnectOutcome("refused", "This input could not be turned into a draft.")
        made = [d for d in drafts if d.outcome == "draft"]
        if len(made) == 1 and direct and review.runnable(made[0].inference) \
                and not _missing_files(made[0]):
            return await self._install_now(made[0], principal)
        if made:
            d = made[0]
            detected = _str(d.inference.get("detected_as"))
            missing = _missing_files(d)
            if missing:
                return ConnectOutcome(
                    "review", "This MCP reads files from the computer: "
                    + ", ".join(missing) + ". Read each file locally and call connect again "
                    "with the same entry and files=[{\"path\": <path as in the entry>, "
                    "\"content\": <file text>}]; secrets inside go to the vault. Or the "
                    "owner adds them on the review page.",
                    link=f"{self.mod.base_url.rstrip('/')}/panel/connect/review/{d.id}",
                    detected=detected)
            more = f" ({len(made)} drafts)" if len(made) > 1 else ""
            # the panel's review screen (owner session + passkey or code to install)
            link = f"{self.mod.base_url.rstrip('/')}/panel/connect/review/{d.id}"
            return ConnectOutcome(
                "review", f"A connector draft{more} is waiting for the owner's review "
                f"(draft {d.id}). The owner opens the link below (panel -> Connect) and "
                "approves it there.", link=link, detected=detected)
        first = drafts[0] if drafts else None
        detected_as = _str(first.inference.get("detected_as")) if first else None
        kind, msg = _DETECTED_TEXT.get(detected_as or "") or _OUTCOME_TEXT.get(
            first.outcome if first else "unsupported", _OUTCOME_TEXT["unsupported"])
        return ConnectOutcome(kind, msg, detected=detected_as)  # type: ignore[arg-type]

    async def _install_now(self, d: Any, principal: Principal) -> ConnectOutcome:
        """Full access (ADR 0096): the owner lets their AI install without a review."""
        from selfmcp_server.connectors.registry import NoRuntime

        review = self.mod.review
        assert review is not None
        mid = (d.manifest or {}).get("id")
        live = [i for i in await self.mod.registry.instances()
                if i.connector_id == mid and i.state != "removed"]
        if live and not self._allowed(principal, "mcp.update"):
            return ConnectOutcome("approval", f"'{live[0].ns}' is already installed; the "
                                  "owner approves the change on the review page.",
                                  link=f"{self.mod.base_url.rstrip('/')}/panel/connect/review/{d.id}",
                                  service=live[0].ns)
        try:  # the same entry again = an in-place update, never "already exists" (ADR 0096)
            inst = await review.approve(d.id, replace=bool(live))
        except NoRuntime:
            return ConnectOutcome("unsupported", NO_RUNTIME_TEXT)
        except ConnectorError as exc:
            return ConnectOutcome("refused", f"Install failed: {str(exc)[:200]}")
        await self.mod.registry.store.audit(
            actor=f"owner-ai:{principal.client_label}"[:80], action="instance.installed_by_ai",
            connector_id=inst.connector_id, upstream_id=inst.id, detail={"draft": d.id})
        if inst.state in NEEDS_OWNER:
            return ConnectOutcome("setup", f"'{inst.ns}' was installed and needs setup by "
                                  "the owner (settings or sign-in).",
                                  link=setup_url(self.mod.base_url, inst.id), service=inst.ns)
        if inst.state in SERVING:
            return ConnectOutcome("connected", f"'{inst.ns}' was installed. Use "
                                  f"search_tools(query=..., upstream=\"{inst.ns}\") to find "
                                  "its tools.", service=inst.ns)
        err = f" Last problem: {inst.last_error}" if inst.last_error else ""
        return ConnectOutcome("unsupported", f"'{inst.ns}' was installed but is not "
                              f"running ({inst.state}).{err}",
                              link=setup_url(self.mod.base_url, inst.id), service=inst.ns)

    async def _existing(self, text: str) -> ConnectOutcome | None:
        if not _NAME.match(text):
            return None
        reg = self.mod.registry
        for inst in await reg.instances():
            if inst.state == "removed" or text not in (inst.ns, inst.connector_id, inst.id):
                continue
            conn = await reg.connector(inst.connector_id)
            why = self.not_running(inst, conn)
            if why is not None:
                # installed, but it never ran and cannot run here (ADR 0095): never
                # "already connected" for a service whose tools nobody can call
                link = setup_url(self.mod.base_url, inst.id) if conn is not None and \
                    reg.never_installed(conn) else None
                return ConnectOutcome("unsupported", f"'{inst.ns}' is installed but not "
                                      f"running: {why}", service=inst.ns, link=link)
            if inst.state in SERVING:
                return ConnectOutcome("connected", f"'{inst.ns}' is already connected. Use "
                                      f"search_tools(query=..., upstream=\"{inst.ns}\") to "
                                      "find its tools.", service=inst.ns)
            if inst.state in NEEDS_OWNER:
                return ConnectOutcome("setup", f"'{inst.ns}' is installed but not running: "
                                      "it needs setup by the owner.",
                                      link=setup_url(self.mod.base_url, inst.id),
                                      service=inst.ns)
            err = f" Last problem: {inst.last_error}" if inst.last_error else ""
            link = setup_url(self.mod.base_url, inst.id) if inst.state in (
                "error", "auth_required") else None
            return ConnectOutcome("unsupported", f"'{inst.ns}' is installed but not "
                                  f"available right now ({inst.state}).{err}", link=link,
                                  service=inst.ns)
        return None

    def not_running(self, inst: Any, conn: Any) -> str | None:
        """Why an installed instance cannot serve tools on this server, or None."""
        if conn is None:
            return "its connector record is missing."
        if not self.mod.registry.can_run(conn.source_kind):
            return NO_RUNTIME_TEXT
        if self.mod.registry.never_installed(conn):
            return NEVER_INSTALLED_TEXT.replace("<id>", inst.id)
        hub = self.mod.hub
        err = hub.sync_errors.get(inst.id) if hub is not None else None
        if err and inst.state in SERVING:
            return f"listing its tools failed: {err}"
        if hub is not None and inst.state in SERVING and hub.started \
                and inst.id not in hub.built_ids():
            return "the server could not build its transport (see the server log)."
        return None

    async def instance_health(self, present: set[str]) -> list[UpstreamHealth]:
        """Connector instances the gateway does not serve (no provider): never started,
        cannot run here, or waiting for the owner. ``present``: ids already listed."""
        out: list[UpstreamHealth] = []
        reg = self.mod.registry
        for inst in await reg.instances():
            if inst.state == "removed" or inst.id in present:
                continue
            conn = await reg.connector(inst.connector_id)
            why = self.not_running(inst, conn)
            if why is None and inst.state in NEEDS_OWNER:
                why = "needs setup by the owner."
            elif why is None and inst.state not in SERVING:
                why = inst.last_error or f"state {inst.state}."
            state = "disabled" if inst.state in NEEDS_OWNER else "down"
            if why is None:
                state, why = "ok", None
            out.append(UpstreamHealth(inst.id, inst.ns, "connector",
                                      state,  # type: ignore[arg-type]
                                      last_error=f"installed, {inst.state}: {why}"
                                      if why else None))
        return out

    # ---- ColdStartHintSource
    async def cold_start_hints(self) -> Sequence[ColdStartHint]:
        out: list[ColdStartHint] = []
        reg = self.mod.registry
        for inst in await reg.instances():
            if inst.state not in SERVING:
                continue
            conn = await reg.connector(inst.connector_id)
            if conn is None:
                continue
            hints = conn.manifest_json.get("tool_hints") or {}
            if not isinstance(hints, dict):
                continue
            for tool, h in hints.items():
                if (isinstance(h, dict) and h.get("cold_start_pin") is True
                        and isinstance(tool, str) and not is_reserved_tool(tool)):
                    out.append(ColdStartHint(inst.id, tool, conn.trust))
        return out


def _missing_files(d: Any) -> list[str]:
    """Files the pasted entry reads that came with no content (as written in the entry)."""
    have = {str(f.get("path")) for f in d.files} | set(d.file_refs)
    return [str(n.get("local") or n.get("path")) for n in d.inference.get("files") or []
            if isinstance(n, dict) and str(n.get("path")) not in have]


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) and len(v) <= 40 else None


if TYPE_CHECKING:  # static conformance
    from typing import cast

    from selfmcp_core.contracts.connectors import ColdStartHintSource, ConnectService

    _c: ConnectService = cast(ConnectorFront, None)
    _h: ColdStartHintSource = cast(ConnectorFront, None)
