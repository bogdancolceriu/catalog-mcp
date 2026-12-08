"""Start the real command over stdio, the way Claude Desktop or Claude Code would.

If anything wrote to stdout besides the protocol (a print, a log line), this test would fail,
because the client reads every line on stdout as a JSON-RPC message.
"""

import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

pytestmark = pytest.mark.anyio


async def test_the_server_speaks_mcp_over_stdio(catalog_dir: Path, db_path: Path) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "catalog_mcp", "serve", "--catalog", str(catalog_dir), "--db", str(db_path)],
    )
    async with Client(params) as client:
        assert client.server_info.name == "catalog-mcp"
        tools = await client.list_tools()
        result = await client.call_tool("query_metric", {"metric": "orders"})
    assert len(tools.tools) == 6
    assert result.structured_content["rows"][0]["orders"] > 0
