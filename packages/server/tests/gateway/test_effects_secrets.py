import pytest

from selfmcp_core.contracts import SecretNotAllowed, VaultLocked
from selfmcp_core.scrub import Scrubber
from selfmcp_core.testing.fakes import DictSecretResolver
from selfmcp_server.gateway import effects
from selfmcp_server.gateway.secrets_inject import check_slots, find_refs, inject


@pytest.mark.parametrize(("name", "declared", "rules", "ann", "want"), [
    ("anything", None, None, None, "send"),                      # unclassified = send
    ("anything", None, None, {"readOnlyHint": True}, "send"),    # annotations never lower
    ("get_x", None, {"read": ["get_*"]}, None, "read"),
    ("get_x", None, {"read": ["get_*"], "send": ["get_x"]}, None, "send"),  # most severe
    ("get_x", None, {"read": ["*"]}, {"destructiveHint": True}, "write"),  # raised
    ("get_x", None, {"read": ["*"]}, {"readOnlyHint": False}, "write"),
    ("get_x", None, {"read": ["*"]}, {"openWorldHint": True}, "send"),
    ("get_x", None, {"read": ["*"]}, {"openWorldHint": True, "readOnlyHint": True}, "read"),
    ("notes_read", "read", {"send": ["*"]}, None, "read"),     # declared (builtin) wins
])
def test_classify(name, declared, rules, ann, want):
    assert effects.classify(name, declared=declared, rules=rules, annotations=ann) == want


def test_find_refs_and_slots():
    args = {"to": "x", "auth": {"token": {"$secret": "gh/token"}},
            "list": [{"$secret": "a/b"}], "bad": {"$secret": "x/y", "extra": 1}}
    refs = dict(find_refs(args))
    assert refs == {"/auth/token": "gh/token", "/list/0": "a/b", "/bad": None}
    check_slots([("/auth/token", "gh/token")], ["/auth/token"])
    check_slots([("/list/0", "a/b")], ["/list/*"])
    with pytest.raises(SecretNotAllowed, match="/to"):
        check_slots([("/to", "gh/token")], ["/auth/token"])
    with pytest.raises(SecretNotAllowed, match="malformed"):
        check_slots([("/bad", None)], ["/bad"])
    escaped = find_refs({"a/b": {"$secret": "r/f"}})
    assert escaped == [("/a~1b", "r/f")]


async def test_inject_registers_value_with_scrubber():
    scrubber = Scrubber()
    res = DictSecretResolver({"gh/token": "value-123456789"})
    args = {"auth": {"token": {"$secret": "gh/token"}}, "keep": [1]}
    out = await inject(args, find_refs(args), res, upstream_id="u_gh", scrubber=scrubber)
    assert out["auth"]["token"] == "value-123456789"
    assert args["auth"]["token"] == {"$secret": "gh/token"}  # original untouched
    assert scrubber.scrub("leak value-123456789") == "leak [redacted]"
    with pytest.raises(VaultLocked):
        await inject(args, find_refs(args), DictSecretResolver({}, locked=True),
                     upstream_id="u_gh")
