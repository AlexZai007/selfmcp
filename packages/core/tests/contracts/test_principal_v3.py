"""Principal v3 (ARCH §5.5, fix F8): principal_id, client_verified, guest principals."""

import dataclasses
import uuid

import pytest

from selfmcp_core.contracts import Principal, guest_principal_id
from selfmcp_core.testing import fakes


def _p(**kw):
    base = dict(connection_id=uuid.uuid4(), client_family="codex", client_label="x",
                mode="compact", scopes=frozenset({"mcp"}), token_kind="static")
    return Principal(**(base | kw))


def test_m1_positional_construction_still_works_and_is_owner():
    p = Principal(uuid.uuid4(), "codex", "laptop", "compact", frozenset({"mcp"}), "static")
    assert p.principal_id == "owner" and p.is_owner and not p.client_verified
    assert p.verified_family is None


def test_owner_cannot_carry_a_guest_id():
    with pytest.raises(ValueError):
        _p(principal_id=guest_principal_id(uuid.uuid4()))


def test_guest_needs_a_well_formed_id():
    with pytest.raises(ValueError):
        _p(kind="guest", principal_id="guest:not-a-uuid")
    with pytest.raises(ValueError):
        _p(kind="guest", principal_id="member:" + str(uuid.uuid4()))


def test_m1_guest_without_id_gets_one_per_connection():
    p = fakes.principal()
    g = dataclasses.replace(p, kind="guest")
    assert g.principal_id == f"guest:{p.connection_id}" and g.is_guest


def test_fake_guest_factory():
    gid = uuid.uuid4()
    g = fakes.principal(kind="guest", guest_id=gid)
    assert g.principal_id == f"guest:{gid}" and g.space_id and g.link_id
    g2 = fakes.guest()
    assert g2.is_guest and g2.client_family == "other" and "mcp" not in g2.scopes


def test_verified_family_only_when_verified():
    assert fakes.principal(family="claude-code").verified_family is None
    assert fakes.principal(family="claude-code", client_verified=True).verified_family \
        == "claude-code"


def test_call_context_device_must_match_principal():
    d = fakes.device_view("work-laptop")
    ctx = fakes.call_context(device=d)
    assert ctx.device is d and ctx.device_id == d.id and ctx.principal_id == "owner"
    with pytest.raises(ValueError):
        fakes.call_context(fakes.principal(), device=d)
