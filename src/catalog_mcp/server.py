"""The MCP server: tools, resources and a prompt over the catalog and the warehouse.

Every tool is read-only and says so in its annotations. Failures the model can fix (an unknown
table, a dimension the metric does not support, a rejected query) come back as ToolError with a
message that tells it what would work. Every call is written to an audit log on stderr; stdout
belongs to the MCP protocol when the server runs over stdio.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

import duckdb
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import __version__
from .catalog import Catalog, Table, metrics_markdown, table_markdown
from .metrics import Filter, MetricQueryError, TimeGrain, compile_metric_query
from .sql_guard import UnsafeQueryError, check_select, with_row_limit
from .warehouse import QueryOutcome, QueryTimeoutError, Warehouse

audit_log = logging.getLogger("catalog_mcp.audit")

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
MAX_SQL_ROWS = 1000

INSTRUCTIONS = """\
This server gives read-only access to the data warehouse of an online shop and to its catalog.
The data is synthetic: orders from 2025-01-01 to 2026-11-30, amounts in RON (Romanian lei).

How to work with it:
1. Find what exists with search_catalog, list_tables or list_metrics. Use describe_table before
   writing SQL against a table you have not seen yet.
2. For business numbers (revenue, GMV, orders, AOV, return rate...) use query_metric. Metric
   definitions are owned by the data team, so the numbers match official reports.
3. Use run_sql only when no metric answers the question. It accepts one SELECT and is capped at
   1000 rows; aggregate in SQL instead of pulling raw rows.
4. When you report a number, say which metric or query produced it.

Customer names, emails and phone numbers are personal data and are not available here.
"""


# --- Tool results. Pydantic models become the tools' output schemas. -------------------------


class TableSummary(BaseModel):
    name: str
    kind: Literal["table", "view"]
    description: str
    owner: str
    row_count: int


class TableList(BaseModel):
    tables: list[TableSummary]


class ColumnInfo(BaseModel):
    name: str
    type: str
    description: str
    references: str | None = None
    accepted_values: list[str] | None = None


class TableDescription(BaseModel):
    name: str
    kind: Literal["table", "view"]
    description: str
    grain: list[str]
    owner: str
    domain: str
    tags: list[str]
    row_count: int
    columns: list[ColumnInfo]
    withheld_columns: list[str] = Field(description="Personal data that exists in the source but not here.")
    metrics: list[str] = Field(description="Metrics computed on this table.")
    sample_rows: list[dict[str, Any]]
    sql: str | None = Field(None, description="Definition of the view, if this is a view.")


class CatalogHit(BaseModel):
    kind: Literal["table", "column", "metric"]
    name: str
    table: str | None = Field(None, description="Table of a column, or model of a metric.")
    description: str


class SearchResult(BaseModel):
    query: str
    hits: list[CatalogHit]


class DimensionInfo(BaseModel):
    name: str
    description: str
    values: list[str] | None = Field(None, description="All values, when there are at most 50.")


class MetricInfo(BaseModel):
    name: str
    label: str
    description: str
    unit: Literal["RON", "count", "ratio"]
    definition: str
    model: str
    time_dimension: str
    dimensions: list[DimensionInfo]
    owner: str


class MetricList(BaseModel):
    metrics: list[MetricInfo]


class QueryResult(BaseModel):
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    truncated: bool = Field(description="True if more rows matched than were returned.")
    elapsed_ms: int
    sql: str = Field(description="The SQL that was executed.")


class MetricResult(QueryResult):
    metric: str
    label: str
    unit: Literal["RON", "count", "ratio"]
    params: list[Any] = Field(description="Values bound to the ? placeholders in sql.")


# --- Server ------------------------------------------------------------------------------------


def create_server(catalog_dir: Path, db_path: Path, *, query_timeout_s: float = 10.0) -> MCPServer:
    catalog = Catalog.load(catalog_dir)
    warehouse = Warehouse(db_path, timeout_s=query_timeout_s)
    table_names = set(catalog.tables)
    # Not a security control (these columns are not in the warehouse at all), but it lets the
    # model tell the user why, instead of guessing from a "column not found" error.
    withheld = {
        column.name: f"{table.name}.{column.name}"
        for table in catalog.tables.values()
        for column in table.withheld_columns
    }

    mcp = MCPServer(
        name="catalog-mcp",
        title="Data catalog and warehouse",
        version=__version__,
        instructions=INSTRUCTIONS,
    )

    def get_table(name: str) -> Table:
        table = catalog.tables.get(name)
        if table is None:
            raise ToolError(f"Unknown table '{name}'. Available tables: {', '.join(sorted(table_names))}.")
        return table

    def dimension_values(model: str, column: str) -> list[str] | None:
        return warehouse.distinct_values(model, column)

    @mcp.tool(title="Search the catalog", annotations=READ_ONLY)
    def search_catalog(
        query: Annotated[str, Field(description="Words to look for, e.g. 'revenue by city' or 'returns'.")],
        limit: Annotated[int, Field(ge=1, le=50, description="Maximum number of hits.")] = 10,
    ) -> SearchResult:
        """Search table, column and metric names, descriptions and business synonyms.

        Start here when you do not know where a concept lives. Hits are ranked; metrics come
        first when scores tie, because they are the governed way to get a number.
        """
        with audited("search_catalog", query=query) as record:
            hits = catalog.search(query, limit)
            record["hits"] = len(hits)
            return SearchResult(
                query=query,
                hits=[
                    CatalogHit(kind=h.kind, name=h.name, table=h.table, description=h.description)
                    for h in hits
                ],
            )

    @mcp.tool(title="List tables", annotations=READ_ONLY)
    def list_tables() -> TableList:
        """List every table and view in the warehouse with its description, owner and size."""
        with audited("list_tables"):
            return TableList(
                tables=[
                    TableSummary(
                        name=table.name,
                        kind=table.kind,
                        description=table.description,
                        owner=table.owner,
                        row_count=warehouse.row_count(table.name),
                    )
                    for table in catalog.tables.values()
                ]
            )

    @mcp.tool(title="Describe a table", annotations=READ_ONLY)
    def describe_table(
        table: Annotated[str, Field(description="Table or view name, e.g. 'fact_orders'.")],
    ) -> TableDescription:
        """Full documentation of one table: grain, owner, columns with types and meanings,
        allowed values, foreign keys, the metrics built on it and three sample rows.
        """
        with audited("describe_table", table=table):
            entry = get_table(table)
            published = [column.name for column in entry.published_columns]
            return TableDescription(
                name=entry.name,
                kind=entry.kind,
                description=entry.description,
                grain=entry.grain,
                owner=entry.owner,
                domain=entry.domain,
                tags=entry.tags,
                row_count=warehouse.row_count(entry.name),
                columns=[
                    ColumnInfo(
                        name=column.name,
                        type=column.type,
                        description=column.description,
                        references=column.references,
                        accepted_values=column.accepted_values,
                    )
                    for column in entry.published_columns
                ],
                withheld_columns=[column.name for column in entry.withheld_columns],
                metrics=[metric.name for metric in catalog.metrics_on(entry.name)],
                sample_rows=warehouse.sample_rows(entry.name, published, order_by=entry.grain),
                sql=entry.sql,
            )

    @mcp.tool(title="List metrics", annotations=READ_ONLY)
    def list_metrics() -> MetricList:
        """List the governed business metrics with their exact definitions, units and the
        dimensions (with their values) each one can be grouped and filtered by.
        """
        with audited("list_metrics"):
            metrics = []
            for metric in catalog.metrics.values():
                model = catalog.tables[metric.model]
                definition = f"{metric.expression} FROM {metric.model}"
                if metric.filter:
                    definition += f" WHERE {metric.filter}"
                metrics.append(
                    MetricInfo(
                        name=metric.name,
                        label=metric.label,
                        description=metric.description,
                        unit=metric.unit,
                        definition=definition,
                        model=metric.model,
                        time_dimension=model.time_dimension or "",
                        dimensions=[
                            DimensionInfo(
                                name=name,
                                description=model.column(name).description,
                                values=dimension_values(model.name, name),
                            )
                            for name in model.dimensions
                        ],
                        owner=metric.owner,
                    )
                )
            return MetricList(metrics=metrics)

    @mcp.tool(title="Query a metric", annotations=READ_ONLY)
    def query_metric(
        metric: Annotated[str, Field(description="Metric name from list_metrics, e.g. 'net_revenue'.")],
        group_by: Annotated[
            list[str] | None, Field(description="Dimensions to break the metric down by, e.g. ['category'].")
        ] = None,
        filters: Annotated[list[Filter] | None, Field(description="Conditions on dimensions.")] = None,
        start_date: Annotated[date | None, Field(description="First day to include (YYYY-MM-DD).")] = None,
        end_date: Annotated[date | None, Field(description="Last day to include (YYYY-MM-DD).")] = None,
        time_grain: Annotated[
            TimeGrain | None, Field(description="Group by period: day, week (starts Monday), month...")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Maximum number of rows.")] = 50,
    ) -> MetricResult:
        """Compute a governed metric, optionally over time and broken down by dimensions.

        This is the preferred way to answer business questions: you choose the metric,
        dimensions, filters and dates, and the server builds the SQL from the definitions in the
        catalog. The result includes that SQL, so you can show how the number was produced.
        """
        group_by = group_by or []
        filters = filters or []
        arguments = {
            "metric": metric,
            "group_by": group_by,
            "filters": [item.model_dump() for item in filters],
            "start_date": start_date,
            "end_date": end_date,
            "time_grain": time_grain,
        }
        with audited("query_metric", **arguments) as record:
            try:
                compiled = compile_metric_query(
                    catalog,
                    metric,
                    group_by=group_by,
                    filters=filters,
                    start_date=start_date,
                    end_date=end_date,
                    time_grain=time_grain,
                    limit=limit,
                    known_values=dimension_values,
                )
                outcome = warehouse.query(compiled.sql, compiled.params, max_rows=limit)
            except (MetricQueryError, QueryTimeoutError) as exc:
                raise ToolError(str(exc)) from exc
            record["rows"] = len(outcome.rows)
            definition = catalog.metrics[metric]
            return MetricResult(
                metric=definition.name,
                label=definition.label,
                unit=definition.unit,
                params=[value.isoformat() if isinstance(value, date) else value for value in compiled.params],
                **_result_fields(outcome, compiled.sql),
            )

    @mcp.tool(title="Run a read-only SQL query", annotations=READ_ONLY)
    def run_sql(
        sql: Annotated[str, Field(description="One DuckDB SELECT statement over the catalog tables.")],
        max_rows: Annotated[int, Field(ge=1, le=MAX_SQL_ROWS, description="Maximum rows to return.")] = 100,
    ) -> QueryResult:
        """Run one read-only SELECT (DuckDB dialect) against the warehouse.

        Use it for questions no metric covers. Only catalog tables can be read; writes, DDL,
        PRAGMA, ATTACH, COPY and table functions are rejected, the query is stopped after a
        few seconds, and at most max_rows rows come back. Prefer aggregating in SQL.
        """
        with audited("run_sql", sql=sql, max_rows=max_rows) as record:
            try:
                checked = check_select(sql, table_names)
                personal = sorted(withheld[name] for name in checked.columns if name in withheld)
                if personal:
                    raise ToolError(
                        f"{', '.join(personal)} is personal data and is not available through this server."
                    )
                executed = with_row_limit(checked, max_rows + 1)
                outcome = warehouse.query(executed, max_rows=max_rows)
            except (UnsafeQueryError, QueryTimeoutError) as exc:
                raise ToolError(str(exc)) from exc
            except duckdb.Error as exc:
                # Binder and conversion errors are useful to the model: it can fix its SQL.
                message = "\n".join(str(exc).strip().splitlines()[:3])
                raise ToolError(f"The database rejected the query: {message}") from exc
            record["rows"] = len(outcome.rows)
            return QueryResult(**_result_fields(outcome, executed))

    for table in catalog.tables.values():
        _register_table_resource(mcp, catalog, warehouse, table)

    @mcp.resource(
        "catalog://metrics",
        name="metrics",
        title="Metric definitions",
        description="Every governed metric with its exact SQL definition.",
        mime_type="text/markdown",
    )
    def metrics_resource() -> str:
        return metrics_markdown(catalog)

    @mcp.prompt(title="Investigate a metric")
    def investigate_metric(
        metric: Annotated[str, Field(description="Metric to investigate, e.g. 'return_rate'.")],
        question: Annotated[str, Field(description="What you want to understand about it.")],
    ) -> str:
        """Walk through a metric step by step: definition, trend, breakdowns, then conclusions."""
        return (
            f"Investigate the metric '{metric}' to answer this question: {question}\n\n"
            "1. Call list_metrics and restate the metric's exact definition in one sentence.\n"
            "2. Use query_metric with time_grain='month' to see the trend over the whole period.\n"
            "3. Break it down with group_by on the dimensions most likely to explain the question.\n"
            "4. If something stands out, narrow down with filters and dates until you can explain it.\n"
            "5. Answer with the key numbers, how each was produced, and what you could not verify."
        )

    return mcp


def _register_table_resource(mcp: MCPServer, catalog: Catalog, warehouse: Warehouse, table: Table) -> None:
    @mcp.resource(
        f"catalog://tables/{table.name}",
        name=table.name,
        title=f"Documentation of {table.name}",
        description=table.description,
        mime_type="text/markdown",
    )
    def table_resource() -> str:
        return table_markdown(table, warehouse.row_count(table.name), catalog.metrics_on(table.name))


def _result_fields(outcome: QueryOutcome, sql: str) -> dict[str, Any]:
    return {
        "columns": outcome.columns,
        "rows": outcome.rows,
        "row_count": len(outcome.rows),
        "truncated": outcome.truncated,
        "elapsed_ms": outcome.elapsed_ms,
        "sql": sql,
    }


@contextmanager
def audited(tool: str, **arguments: Any) -> Iterator[dict[str, Any]]:
    """Log one JSON line per tool call: what was asked, how it ended and how long it took."""
    record: dict[str, Any] = {"tool": tool, "arguments": arguments}
    started = time.perf_counter()
    try:
        yield record
        record["outcome"] = "ok"
    except ToolError as exc:
        record["outcome"] = "rejected"
        record["error"] = str(exc)[:500]
        raise
    except Exception as exc:
        record["outcome"] = "error"
        record["error"] = type(exc).__name__
        raise
    finally:
        record["ms"] = round((time.perf_counter() - started) * 1000)
        audit_log.info(json.dumps(record, default=str, ensure_ascii=False))
