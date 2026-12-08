"""The server seen through the MCP protocol, with an in-memory client."""

import anyio
import pytest
from mcp import Client

pytestmark = pytest.mark.anyio

TOOLS = {"search_catalog", "list_tables", "describe_table", "list_metrics", "query_metric", "run_sql"}


async def test_every_tool_is_read_only_and_typed(server) -> None:
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
    assert {tool.name for tool in tools} == TOOLS
    for tool in tools:
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.open_world_hint is False
        assert tool.output_schema is not None
        assert tool.description


async def test_instructions_tell_the_model_how_to_work(server) -> None:
    async with Client(server) as client:
        assert "query_metric" in client.instructions
        assert "synthetic" in client.instructions


async def test_query_metric_returns_rows_and_the_sql_behind_them(server) -> None:
    async with Client(server) as client:
        result = await client.call_tool(
            "query_metric",
            {
                "metric": "net_revenue",
                "group_by": ["channel"],
                "filters": [{"dimension": "category", "op": "in", "value": ["Laptops", "Phones"]}],
                "start_date": "2026-01-01",
            },
        )
    assert not result.is_error
    data = result.structured_content
    assert data["columns"] == ["channel", "net_revenue"]
    assert {row["channel"] for row in data["rows"]} == {"app", "web"}
    assert 'FROM "order_lines"' in data["sql"]
    assert data["params"] == ["2026-01-01", "Laptops", "Phones"]


async def test_describe_table_shows_columns_samples_and_withheld_data(server) -> None:
    async with Client(server) as client:
        result = await client.call_tool("describe_table", {"table": "dim_customers"})
    data = result.structured_content
    assert data["withheld_columns"] == ["full_name", "email", "phone"]
    assert "email" not in {column["name"] for column in data["columns"]}
    assert len(data["sample_rows"]) == 3


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("describe_table", {"table": "customers"}, "Unknown table 'customers'"),
        ("run_sql", {"sql": "DELETE FROM fact_orders"}, "Only SELECT"),
        ("run_sql", {"sql": "SELECT email FROM dim_customers"}, "personal data"),
        ("run_sql", {"sql": "SELECT revenue FROM fact_orders"}, "Binder Error"),
        ("query_metric", {"metric": "gmv", "group_by": ["region"]}, "Allowed dimensions"),
        ("run_sql", {"sql": "SELECT 1", "max_rows": 5000}, "max_rows"),
    ],
)
async def test_mistakes_come_back_as_readable_tool_errors(
    server, tool: str, arguments: dict, message: str
) -> None:
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    assert result.is_error
    assert message in result.content[0].text


async def test_run_sql_reports_truncation(server) -> None:
    async with Client(server) as client:
        result = await client.call_tool("run_sql", {"sql": "SELECT order_id FROM fact_orders", "max_rows": 2})
    assert result.structured_content["row_count"] == 2
    assert result.structured_content["truncated"] is True


async def test_resources_document_every_table_and_metric(server) -> None:
    async with Client(server) as client:
        uris = {str(resource.uri) for resource in (await client.list_resources()).resources}
        page = await client.read_resource("catalog://tables/order_lines")
    assert "catalog://metrics" in uris
    assert "catalog://tables/fact_orders" in uris
    assert "Metrics computed on this model" in page.contents[0].text


async def test_the_prompt_guides_an_investigation(server) -> None:
    async with Client(server) as client:
        prompt = await client.get_prompt("investigate_metric", {"metric": "return_rate", "question": "Why?"})
    assert "return_rate" in prompt.messages[0].content.text


async def test_concurrent_calls_do_not_interfere(server) -> None:
    results = {}

    async def call(client: Client, n: int) -> None:
        result = await client.call_tool(
            "run_sql", {"sql": f"SELECT {n} AS n, COUNT(*) AS c FROM order_lines"}
        )
        results[n] = result.structured_content["rows"][0]

    async with Client(server) as client, anyio.create_task_group() as group:
        for n in range(20):
            group.start_soon(call, client, n)
    assert sorted(results) == list(range(20))
    assert all(row["n"] == n for n, row in results.items())
