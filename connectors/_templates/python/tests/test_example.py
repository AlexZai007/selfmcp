"""Template tests: run with ``uv run pytest`` inside the connector folder or from the repo."""

from example_connector.server import build_server
from mcp import Client


async def test_hello() -> None:
    async with Client(build_server(greeting="Hi")) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "hello" in names
        res = await client.call_tool("hello", {"name": "Ada"})
        assert not res.is_error
        assert res.content[0].text == "Hi, Ada!"  # type: ignore[union-attr]
