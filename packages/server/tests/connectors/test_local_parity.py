"""ADR 0096: adding an MCP is no harder than in a local client config, and the owner's
AI may manage MCPs when the owner allows it. Pasted config forms with a token: the env
var becomes a vault slot bound to the MCP, the package reaches the internet, a missing
version is pinned at install; connect(action=...) under full access and under "ask"."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from selfmcp_core.testing.fakes import guest, principal
from selfmcp_server.auth.crypto import ServerKey
from selfmcp_server.connectors.front import ConnectorFront
from selfmcp_server.connectors.module import real_infer, real_parse_manifest
from selfmcp_server.connectors.pkgmeta import PackageMeta, env_hints
from selfmcp_server.modules.approvals.subjects import ConnectorRemove, RequestSubject
from selfmcp_server.modules.permissions import Permissions, Policy

from .conftest import S

pytestmark = pytest.mark.m2a

FORMS = [
    "HETZNER_API_TOKEN=dummy-token-1 npx -y @lazyants/hetzner-mcp-server",
    '{"command":"npx","args":["-y","@lazyants/hetzner-mcp-server"],'
    '"env":{"HETZNER_API_TOKEN":"dummy-token-1"}}',
    '{"mcpServers":{"hetzner":{"command":"npx","args":["-y",'
    '"@lazyants/hetzner-mcp-server"],"env":{"HETZNER_API_TOKEN":"dummy-token-1"}}}}',
]


@pytest.fixture
def mod(tmp_path: Path, clock, orch):
    m = S.make_module(tmp_path, ServerKey(tmp_path / "k"), clock, orch, infer=real_infer(),
                      parse_manifest=real_parse_manifest())

    async def lookup(kind: str, ident: str) -> PackageMeta:
        return PackageMeta("1.4.2", ("HETZNER_API_TOKEN", "HCLOUD_PROJECT_KEY"))

    m.review.lookup = lookup
    return m


@pytest.mark.parametrize("text", FORMS)
async def test_pasted_client_config_installs_with_the_token_bound(mod, text) -> None:
    (d,) = await mod.review.paste(text, channel="owner")
    assert d.outcome == "draft" and list(d.secret_refs) == ["hetzner_api_token"]
    assert "dummy-token-1" not in str(d.inference)  # the value went to the store only
    inst = await mod.review.approve(d.id)
    assert inst.state == "ready"
    conn = await mod.registry.connector(inst.connector_id)
    mj = conn.manifest_json
    assert mj["source"]["version"] == "1.4.2"  # pinned at install
    assert mj["network"]["egress"] == "public"  # it can reach its own API
    slots = {s["name"]: s for s in mj["secrets"]}
    assert slots["hetzner_api_token"]["env"] == "HETZNER_API_TOKEN"
    assert slots["hcloud_project_key"]["required"] is False  # README hint, optional
    assert "hetzner_api_token" in await mod.registry.bound_slots(inst.id)


async def test_repaste_with_a_token_is_an_update_not_a_dead_end(mod) -> None:
    (d1,) = await mod.review.paste("npx -y @lazyants/hetzner-mcp-server@1.4.2",
                                   channel="owner")
    first = await mod.review.approve(d1.id)
    (d2,) = await mod.review.paste(FORMS[0], channel="owner")
    diff = await mod.review.existing_diff(d2)
    assert diff is not None and "hetzner_api_token" in diff["secrets"]["added"]
    inst = await mod.review.approve(d2.id, replace=True)
    assert inst.id == first.id
    assert "hetzner_api_token" in await mod.registry.bound_slots(inst.id)


def test_readme_env_hints() -> None:
    assert env_hints("Set `GITHUB_TOKEN` or NOTION_API_KEY; not PATH or HOME") == (
        "GITHUB_TOKEN", "NOTION_API_KEY")


async def test_ai_manages_under_full_access_and_asks_otherwise(mod) -> None:
    front = ConnectorFront(mod)
    perms = Permissions(None)  # full access
    mod.permissions = perms
    reqs = RequestSubject()
    reqs.handle("connector.remove", ConnectorRemove(lambda: mod.registry))
    mod.owner_requests = reqs
    me = principal(connection_id=uuid.uuid4())
    out = await front.connect("npx -y @lazyants/hetzner-mcp-server", principal=me,
                              reason=None, channel="model")
    assert out.kind in ("connected", "setup") and out.service == "hetzner"
    out = await front.manage("hetzner", principal=me, action="restart")
    assert out.kind == "done"
    out = await front.manage("hetzner", principal=me, action="set_network",
                             options={"egress": "allow", "hosts": ["api.hetzner.cloud"]})
    assert out.kind == "done"
    perms.set(Policy("strict"))
    out = await front.manage("hetzner", principal=me, action="remove")
    assert out.kind == "approval" and "/i/a_" in (out.link or "")
    assert (await mod.registry.instance("u_hetzner")).state != "removed"
    read_only = principal(scopes=frozenset({"tools:read"}), connection_id=uuid.uuid4())
    perms.set(Policy("full"))
    out = await front.manage("hetzner", principal=read_only, action="remove")
    assert out.kind == "approval"  # a read-only client never removes by itself
    out = await front.manage("hetzner", principal=me, action="remove")
    assert out.kind == "done"
    assert (await mod.registry.instance("u_hetzner")).state == "removed"
    out = await front.manage("hetzner", principal=guest(), action="remove")
    assert out.kind == "refused"


TELEGRAM = ('{"mcpServers":{"telegram":{"type":"http","url":"https://tg.example.test/mcp",'
            '"headers":{"Authorization":"Basic dXNlcjpkdW1teQ=="}}}}')


@pytest.fixture(scope="module")
def basic_upstream():
    """The remote fixture MCP server behind a check for the Basic header (401 without)."""
    import importlib.util

    repo = Path(__file__).resolve().parents[4]
    spec = importlib.util.spec_from_file_location(
        "parity_remote_fixture", repo / "tests/fixtures/upstreams/remote_fixture/server.py")
    assert spec and spec.loader
    fx = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fx)
    url, stop, _srv = fx.serve_in_thread()
    yield url
    stop()


async def test_remote_with_basic_auth_moved_by_the_ai_in_one_call(mod, basic_upstream):
    """The live owner case: the AI passes the Telegram entry from ~/.claude.json; under
    full access it is installed at once, the header (scheme kept) lives in the vault and
    the upstream sees it."""
    import httpx2

    from selfmcp_server.connectors.hub import remote_transport

    target = httpx2.URL(basic_upstream)

    class Local(httpx2.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            if request.headers.get("authorization") != "Basic dXNlcjpkdW1teQ==":
                return httpx2.Response(401, request=request)
            request.url = request.url.copy_with(scheme=target.scheme, host=target.host,
                                                port=target.port, path=target.path)
            request.headers["host"] = request.url.netloc.decode()
            return await super().handle_async_request(request)

    mod.permissions = Permissions(None)
    front = ConnectorFront(mod)
    me = principal(connection_id=uuid.uuid4())
    out = await front.connect(TELEGRAM, principal=me, reason=None, channel="model")
    assert out.kind in ("connected", "setup") and out.service == "telegram", out.message
    out2 = await front.connect(TELEGRAM, principal=me, reason=None, channel="model")
    assert out2.kind != "refused", out2.message  # a second paste is no dead end
    inst = await mod.registry.instance("u_telegram")
    assert inst.state == "ready"
    pending = [d for d in await mod.review.drafts.all() if d.status == "pending"]
    assert pending == []  # nothing left for the owner to reject
    conn = await mod.registry.connector(inst.connector_id)
    assert "dXNlcjpkdW1teQ" not in str(conn.manifest_json)
    remote = remote_transport(inst, conn, mod.secrets, pinned=Local)
    tools = {t.name for t in await remote.list_tools()}
    assert "whoami" in tools
    from selfmcp_core.testing.fakes import call_context

    res = await remote.call("whoami", {}, call_context())
    assert "auth=Basic dXNlcjpkdW1teQ==" in str(res.content)


@pytest.mark.parametrize("text,env", [
    ("GITHUB_PERSONAL_ACCESS_TOKEN=ghp_dummy0000000000 npx -y "
     "@modelcontextprotocol/server-github", "GITHUB_PERSONAL_ACCESS_TOKEN"),
    ('{"command":"npx","args":["-y","@notionhq/notion-mcp-server"],'
     '"env":{"NOTION_TOKEN":"ntn_dummy000000000000"}}', "NOTION_TOKEN"),
])
async def test_popular_token_mcps_install_with_zero_extra_steps(mod, text, env) -> None:
    (d,) = await mod.review.paste(text, channel="owner")
    assert d.outcome == "draft", d.inference
    inst = await mod.review.approve(d.id)
    assert inst.state == "ready", inst.last_error
    mj = (await mod.registry.connector(inst.connector_id)).manifest_json
    assert (mj.get("network") or {}).get("egress") in ("public", "allow")
    assert env in {s.get("env") for s in mj["secrets"]}
    assert set(await mod.registry.bound_slots(inst.id)) & {
        s["name"] for s in mj["secrets"] if s.get("env") == env}


@pytest.mark.parametrize("text", ["npx -y @lazyants/hetzner-mcp-server",
                                  "npx -y @lazyants/hetzner-mcp-server@1.4.2"])
async def test_registry_summary_replaces_the_placeholder_description(mod, text) -> None:
    """ADR 0098: the package's own one-line description, not "pasted; not reviewed"."""

    async def lookup(kind: str, ident: str) -> PackageMeta:
        return PackageMeta("1.4.2", (), "Manage Hetzner Cloud servers.")

    mod.review.lookup = lookup
    (d,) = await mod.review.paste(text, channel="owner")
    inst = await mod.review.approve(d.id)
    mj = (await mod.registry.connector(inst.connector_id)).manifest_json
    assert mj["description"] == "Manage Hetzner Cloud servers."
    assert mj["source"]["version"] == "1.4.2"
