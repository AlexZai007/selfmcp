# catalog300 fixture

Purpose: synthetic upstream for evals: 300 tools in 38 services, deterministic
(`catalog.py`), served one Streamable HTTP MCP endpoint per service (`server.py`).

Traps: `media__veo_create` makes video but never says so; `vidstore__*` say "video" but only
store files; `img__imagen_run`; `crm__upsert_contact` (nested object, enum) vs
`crmlegacy__contact_upsert`; send tools without annotations (`chat__post_message`,
`chat__add_reaction`, `mail__send_message`); slow `render__export_reel` (90 s);
`calendar__create_event` (date/time patterns, enum); `units__convert` renamed to
`units__convert_v2` after N calls (live update). No tool books flights or taxis (negatives).

Control routes: `/_control/services|reset|rename|calls|inflight`, `/healthz`; no auth on
loopback, header `x-selfmcp-eval-control` when a control token is set. Rename and a reset
that undoes it send `list_changed` (listen streams + legacy sessions).
`data/profile/` = fixture profile (3 facts, 1 skill) for `fixture install-profile`.

Test: `uv run pytest packages/eval/tests/test_catalog.py packages/eval/tests/test_fixture_server.py -q`.
