import dataclasses
import uuid

import pytest

import selfmcp_core.contracts as c
from selfmcp_core.testing import fakes


def test_all_exports_resolve():
    for name in c.__all__:
        assert getattr(c, name) is not None


def test_principal_is_frozen_with_owner_default():
    p = c.Principal(uuid.uuid4(), "codex", "laptop", "compact", frozenset({"mcp"}), "static")
    assert p.kind == "owner" and p.space_id is None and p.eval_run_id is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.mode = "full"  # type: ignore[misc]


def test_catalog_entry_field_order_matches_plan():
    names = [f.name for f in dataclasses.fields(c.CatalogEntry)]
    assert names == ["id", "upstream_id", "namespace", "name", "exposed_name", "description",
                     "purpose_line", "input_schema", "effect", "tags_en", "tags_ru", "status",
                     "def_hash", "pinned_manual", "pinned_auto", "long_running", "secret_slots",
                     "sensitive_output"]


def test_call_record_has_no_args_field():
    names = {f.name for f in dataclasses.fields(c.CallRecord)}
    assert "args" not in names and "args_hash" in names


@pytest.mark.parametrize("impl,proto", [
    (fakes.StaticToolProvider("x", []), c.ToolProvider),
])
def test_runtime_checkable_provider(impl, proto):
    assert isinstance(impl, proto)


def test_fakes_satisfy_protocols_statically():
    # mypy checks these assignments; at runtime this just builds the bundle.
    s = fakes.FakeServices.build()
    catalog: c.CatalogStore = s.catalog
    tiering: c.TieringEngine = s.tiering
    dispatcher: c.Dispatcher = s.dispatcher
    upstreams: c.UpstreamRegistry = s.upstreams
    calllog: c.CallLog = s.calllog
    events: c.EventBus = s.events
    secrets: c.SecretResolver = s.secrets
    outbox: c.Outbox = s.outbox
    profile: c.ProfileSource = s.profile
    assert all([catalog, tiering, dispatcher, upstreams, calllog, events, secrets, outbox,
                profile])


def test_secret_errors_have_codes():
    assert c.VaultLocked.code == "vault_locked"
    assert c.SecretNotAllowed.code == "secret_not_allowed"
    assert issubclass(c.VaultLocked, c.SecretError)


def test_call_context_exposes_device_and_client_separately():
    dev = uuid.uuid4()
    ctx = fakes.call_context(fakes.principal(family="codex", device_id=dev))
    assert ctx.device_id == dev and ctx.client_family == "codex"
    assert fakes.call_context().device_id is None
