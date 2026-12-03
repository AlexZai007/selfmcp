"""claude.ai runner: stub (PLAN M3 WS-Eval; ARCH §17.4; runs blocked on B3).

claude.ai has no headless CLI: a scenario is a chat in a browser on a test account that
already has the hub added as a custom connector named ``self``. This module fixes the
runner's contract with the harness and everything that can be tested without that
account; the page automation itself is the ``WebChat`` port, with no implementation yet.

What is here:
- ``ClaudeWebRunner``: the ``Runner`` protocol (family ``claude-web``, mode ``compact``).
  ``available()`` is False until a ``WebChat`` driver is given, so the harness reports the
  client as skipped, never as a failed scenario;
- ``parse_web_turns``: the driver's turn list -> ``Transcript`` (same canonical tool names
  as the CLI runners), so metrics and predicates need no web-specific code;
- the limits a real driver must respect, as checks: only the hub arm (the baseline arm
  needs per-run MCP servers, which an account-level connector list cannot give), and no
  per-run bearer token (the connection is the account's OAuth grant).

What a real driver still needs (all owner-blocked, B3): a throwaway claude.ai account, a
saved Playwright storage state (``SELFMCP_EVAL_CLAUDE_WEB_STATE``), the hub reachable at a
public https URL and added as connector ``self``, and a way to tie the hub's ``tool_call``
rows to one run (the connection is shared by all runs: runs must be sequential and
matched by time window, or the driver must pass a run marker the hub records).
Playwright is the optional ``web`` extra and is imported only by a driver.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol

from selfmcp_eval.observations import ObservedCall
from selfmcp_eval.runners.base import RunnerOutput, RunSpec
from selfmcp_eval.transcripts import HUB_SERVER, Transcript, _apply_result, map_mcp_tool

STATE_ENV = "SELFMCP_EVAL_CLAUDE_WEB_STATE"
BLOCKED = ("claude.ai runner is a stub: no browser driver yet (needs a test account and a "
           "saved login, blocker B3)")


class WebChat(Protocol):
    """One browser session on claude.ai. ``ask`` opens a new chat, sends the prompt, waits
    for the answer to finish (or ``timeout_s``) and returns the turns as plain dicts:

    ``{"type": "tool_use", "id", "server", "tool", "input"}``,
    ``{"type": "tool_result", "id", "text", "is_error"}``,
    ``{"type": "text", "text"}`` and optionally one ``{"type": "connectors", "names": [...]}``
    listing the connectors enabled in the chat. ``server`` is the connector's name as the
    account shows it. Raises ``TimeoutError`` when the answer did not finish in time."""

    def ready(self) -> tuple[bool, str]: ...
    async def ask(self, prompt: str, *, timeout_s: float,
                  model: str | None) -> list[dict[str, Any]]: ...


def parse_web_turns(turns: list[dict[str, Any]], hub_server: str = HUB_SERVER) -> Transcript:
    tr = Transcript()
    pending: dict[str, ObservedCall] = {}
    for ev in turns:
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        if kind == "connectors":
            names = [str(n) for n in ev.get("names") or []]
            tr.init_seen = True
            tr.mcp_servers = [{"name": n, "status": "connected"} for n in names]
        elif kind == "tool_use":
            args = ev.get("input") if isinstance(ev.get("input"), dict) else None
            tool, call_kind, args = map_mcp_tool(str(ev.get("server") or ""),
                                                 str(ev.get("tool") or ""), args, hub_server)
            call = ObservedCall(tool, call_kind, "ok", "transcript", args=args)  # type: ignore[arg-type]
            tr.calls.append(call)
            pending[str(ev.get("id"))] = call
        elif kind == "tool_result":
            found = pending.pop(str(ev.get("id")), None)
            if found is not None:
                _apply_result(found, str(ev.get("text") or ""), bool(ev.get("is_error")))
        elif kind == "text" and isinstance(ev.get("text"), str):
            tr.final_text = ev["text"]  # the last text turn is the answer
    return tr


class ClaudeWebRunner:
    name = "claude-web"
    family = "claude-web"
    default_mode = "compact"

    def __init__(self, *, driver: WebChat | None = None,
                 hub_server: str = HUB_SERVER) -> None:
        self.driver = driver
        self.hub_server = hub_server

    def available(self) -> tuple[bool, str]:
        if self.driver is None:
            return False, BLOCKED
        return self.driver.ready()

    def variant(self) -> str:
        return "default"

    def isolation(self) -> str:
        return ("claude.ai test account in a browser; the hub is the account's connector "
                f"'{self.hub_server}' (shared by all runs: run sequentially)")

    def check(self, spec: RunSpec) -> str | None:
        """Why this spec cannot be run on claude.ai as labelled, or None."""
        if spec.arm != "hub":
            return "claude.ai runs only the hub arm (connectors are set on the account)"
        if [s.name for s in spec.servers] != [self.hub_server]:
            return f"claude.ai reaches the hub only as the account connector '{self.hub_server}'"
        return None

    async def run(self, spec: RunSpec) -> RunnerOutput:
        ok, why = self.available()
        if not ok or self.driver is None:
            return RunnerOutput(Transcript(), error=f"skipped: {why}")
        bad = self.check(spec)
        if bad is not None:
            return RunnerOutput(Transcript(), invalid=bad)
        spec.workdir.mkdir(parents=True, exist_ok=True)
        out_path = Path(spec.workdir) / "transcript.jsonl"
        try:
            turns = await self.driver.ask(spec.prompt, timeout_s=spec.timeout_s,
                                          model=spec.model)
        except TimeoutError:
            return RunnerOutput(Transcript(), timed_out=True)
        except Exception as exc:  # a broken page is a runner error, not a model failure
            return RunnerOutput(Transcript(), error=f"claude.ai driver failed: "
                                                    f"{type(exc).__name__}")
        with out_path.open("w", encoding="utf-8") as fh:
            for ev in turns:
                fh.write(json.dumps(ev, ensure_ascii=False, default=str) + "\n")
        tr = parse_web_turns(turns, self.hub_server)
        invalid = None
        if tr.init_seen and self.hub_server not in [s["name"] for s in tr.mcp_servers]:
            invalid = f"connector '{self.hub_server}' was not enabled in the chat"
        return RunnerOutput(tr, transcript_path=out_path, invalid=invalid,
                            command=["claude.ai", "new-chat"])
