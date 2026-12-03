"""WS-Relay acceptance against Postgres (PLAN M2b: ``-m m2b``; ADR 0020 #20): an upstream
form elicitation lands in the Inbox, survives a process restart, is answered from the CLI
and is never relayed to the AI client for a ``community`` instance."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from typing import Any

import mcp_types as types
import pytest
from mcp import Client
from mcp.server.mcpserver import Context, MCPServer
from sqlalchemy import text
from typer.testing import CliRunner

from selfmcp_core.contracts.tools import ToolResult
from selfmcp_core.testing.fakes import call_context, principal
from selfmcp_server.app import AppContext
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.gateway.elicit_relay import (
    ElicitRelay,
    OwnerSession,
    PgElicitStore,
    RelayNotAllowed,
    build_cli,
    get_relay,
)

pytestmark = [pytest.mark.m2b, pytest.mark.gateway, pytest.mark.integration]

SCHEMA = {"type": "object", "required": ["folder"], "properties": {
    "folder": {"type": "string", "enum": ["Inbox", "Archive"]}}}
ASK = "Which folder should be searched?"
FORM_CAPS: dict[str, Any] = {"elicitation": {"form": {}, "url": {}}}
CLI = OwnerSession("cli")


@dataclass
class Inst:
    id: str
    title: str = "Community notes"
    trust: str = "community"


def upstream() -> MCPServer:
    srv = MCPServer("fixture-upstream")

    @srv.tool()
    async def search(query: str, ctx: Context) -> Any:
        got: Any = (ctx.input_responses or {}).get("q")
        if got is None:
            return types.InputRequiredResult(request_state="s1", input_requests={
                "q": types.ElicitRequest(params=types.ElicitRequestFormParams(
                    message=ASK, requested_schema=SCHEMA))})
        if got.action != "accept":
            return f"upstream saw {got.action}"
        return f"{query} in {got.content['folder']}"

    return srv


def _relay(db_engine: Any, tmp_path: Any) -> ElicitRelay:
    """A fresh relay over the same database = another process (server vs CLI)."""
    return ElicitRelay(PgElicitStore(lambda: db_engine),
                       signer=ServerKey(tmp_path / "server.key"))


async def _call(relay: ElicitRelay, inst: Inst, p: Any, args: dict[str, Any]
                ) -> tuple[ToolResult, Any]:
    s = relay.session(inst, "search", args, call_context(p, call_id="c_" + uuid.uuid4().hex))
    async with Client(upstream(), elicitation_callback=s.callback) as c:
        r = await c.call_tool("search", args)
    res = await s.finish(ToolResult(content=[b.model_dump(by_alias=True, exclude_none=True)
                                             for b in r.content],
                                    is_error=bool(r.is_error)))
    return res, s


async def test_form_elicitation_lands_in_inbox_never_relayed_for_community(
        db_engine: Any, tmp_path: Any) -> None:
    inst = Inst(id="u_" + uuid.uuid4().hex[:8])
    owner = principal(connection_id=uuid.uuid4())
    args = {"query": "invoices"}
    relay = _relay(db_engine, tmp_path)

    res, s = await _call(relay, inst, owner, args)
    assert not res.is_error and res.structured
    assert res.structured["status"] == "owner_input_required"
    assert "asked the owner a question in the SelfMCP Inbox" in res.content[0]["text"]
    assert ASK not in json.dumps(res.content)  # upstream text stays out of the model channel
    [qid] = res.structured["inbox_items"]

    # never relayed for a community instance: not by default, not with a toggle request,
    # not with a toggle row forced into the database
    assert await s.relay_request(FORM_CAPS) is None
    with pytest.raises(RelayNotAllowed):
        await relay.set_relay(inst, True, session=CLI)
    await relay.store.set_relay(inst.id, True)
    assert await s.relay_request(FORM_CAPS) is None

    # the stored item, as another process sees it
    other = _relay(db_engine, tmp_path)
    item = await other.get(qid)
    assert (item.status, item.instance_id, item.trust, item.mode) == (
        "pending", inst.id, "community", "form")
    assert item.view()["question"] == f"Community notes asks: {ASK}"
    async with db_engine.connect() as conn:
        n = (await conn.execute(text(
            "select count(*) from settings where key = :k"),
            {"k": f"elicit_relay/item/{qid}"})).scalar_one()
    assert n == 1

    # a call with other arguments, or from another connection, cannot take the answer
    await other.answer(qid, {"folder": "Archive"}, session=CLI)
    res2, _ = await _call(relay, inst, principal(connection_id=uuid.uuid4()), args)
    assert res2.structured and res2.structured["status"] == "owner_input_required"
    res3, _ = await _call(relay, inst, owner, {"query": "payroll"})
    assert res3.structured and res3.structured["status"] == "owner_input_required"

    # the same call again gets it, exactly once (two racing retries: one winner)
    a, b = await asyncio.gather(_call(relay, inst, owner, args),
                                _call(other, inst, owner, args))
    texts = sorted(r.content[0]["text"] for r, _ in (a, b))
    assert texts[1] == "invoices in Archive"
    assert "asked the owner a question" in texts[0]
    assert (await relay.get(qid)).status == "delivered"
    assert (await relay.get(qid)).answer is None


async def test_racing_first_calls_file_one_question_and_cap_holds(db_engine: Any,
                                                                 tmp_path: Any) -> None:
    """Two processes asking the same question for the same call at once end with one Inbox
    item; many different calls at once never pass the per-instance cap."""
    inst = Inst(id="u_" + uuid.uuid4().hex[:8])
    owner = principal(connection_id=uuid.uuid4())
    one, two = _relay(db_engine, tmp_path), _relay(db_engine, tmp_path)
    got = await asyncio.gather(*[_call(r, inst, owner, {"query": "same"})
                                 for r in (one, two, one, two)])
    ids = {tuple(res.structured["inbox_items"]) for res, _ in got if res.structured}
    assert len(ids) == 1
    mine = [i for i in await one.items(pending_only=True) if i.instance_id == inst.id]
    assert len(mine) == 1 and mine[0].asked_by == "owner"

    await asyncio.gather(*[_call((one, two)[n % 2], inst, owner, {"query": f"q{n}"})
                           for n in range(30)])
    mine = [i for i in await one.items(pending_only=True) if i.instance_id == inst.id]
    assert len(mine) == 20


async def test_curated_instance_relays_only_with_owner_toggle(db_engine: Any,
                                                              tmp_path: Any) -> None:
    inst = Inst(id="u_" + uuid.uuid4().hex[:8], title="Calendar", trust="curated")
    owner = principal(connection_id=uuid.uuid4())
    relay = _relay(db_engine, tmp_path)
    _, s = await _call(relay, inst, owner, {"query": "x"})
    assert await s.relay_request(FORM_CAPS) is None
    await relay.set_relay(inst, True, session=CLI)
    out = await s.relay_request(FORM_CAPS)
    assert out is not None and out.request_state
    [req] = (out.input_requests or {}).values()
    assert req.params.message == f"Calendar asks: {ASK}"  # type: ignore[union-attr]
    done = await _relay(db_engine, tmp_path).accept_relayed(
        out.request_state, {"upstream_question": {"action": "accept", "content": {
            "folder": "Inbox"}}}, inst=inst, principal=owner)
    assert done.answered_via == "client"
    res, _ = await _call(relay, inst, owner, {"query": "x"})
    assert res.content[0]["text"] == "x in Inbox"


def test_cli_lists_and_answers_stored_items(db_settings: Any, monkeypatch: Any) -> None:
    """``selfmcp inbox list|answer`` in its own process state (own engine per command)."""
    monkeypatch.setenv("SELFMCP_GATEWAY_STORE", "postgres")
    inst = Inst(id="u_" + uuid.uuid4().hex[:8])
    owner = principal(connection_id=uuid.uuid4())
    args = {"query": "cli"}

    async def call() -> ToolResult:
        ctx = AppContext(db_settings)
        try:
            return (await _call(get_relay(ctx), inst, owner, args))[0]
        finally:
            await ctx.engine.dispose()

    first = asyncio.run(call())
    assert first.structured
    [qid] = first.structured["inbox_items"]

    runner = CliRunner()
    app = build_cli(AppContext(db_settings))
    listed = runner.invoke(app, ["list"])
    assert listed.exit_code == 0 and qid in listed.output
    assert f"Community notes asks: {ASK}" in listed.output
    assert runner.invoke(app, ["answer", qid, "--set", "folder=Trash"]).exit_code != 0
    ok = runner.invoke(app, ["answer", qid, "--set", "folder=Inbox"])
    assert ok.exit_code == 0, ok.output
    assert qid not in runner.invoke(app, ["list"]).output

    assert asyncio.run(call()).content[0]["text"] == "cli in Inbox"
