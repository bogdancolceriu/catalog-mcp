"""Compile a structured metric request into parameterised SQL.

The assistant never writes metric SQL. It picks a metric, dimensions to group by, filters and a
date range; the expressions come from metrics.yml and every value it supplies is bound as a
query parameter. Dimension names are checked against an allow-list before they become part of
the query, so there is nothing for it to inject into.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal, get_args

from pydantic import BaseModel, Field

from .build import quote_ident
from .catalog import Catalog

TimeGrain = Literal["day", "week", "month", "quarter", "year"]
TIME_GRAINS = get_args(TimeGrain)
_SQL_OPERATORS = {"=": "=", "!=": "<>", "in": "IN", "not in": "NOT IN"}


class MetricQueryError(ValueError):
    """The request does not fit the metric; the message says what would."""


class Filter(BaseModel):
    dimension: str = Field(description="A dimension of the metric, for example 'category'.")
    op: Literal["=", "!=", "in", "not in"] = Field("=", description="Comparison operator.")
    value: str | list[str] = Field(
        description="One value for = and !=, a list for 'in' and 'not in'. Values are case-sensitive."
    )


@dataclass(frozen=True)
class CompiledQuery:
    sql: str
    params: list[Any]


def compile_metric_query(
    catalog: Catalog,
    metric_name: str,
    *,
    group_by: Sequence[str] = (),
    filters: Sequence[Filter] = (),
    start_date: date | None = None,
    end_date: date | None = None,
    time_grain: str | None = None,
    limit: int = 50,
    known_values: Callable[[str, str], list[str] | None] | None = None,
) -> CompiledQuery:
    metric = catalog.metrics.get(metric_name)
    if metric is None:
        raise MetricQueryError(
            f"Unknown metric '{metric_name}'. Available metrics: {', '.join(catalog.metrics)}."
        )
    model = catalog.tables[metric.model]
    time_dimension = model.time_dimension
    allowed = model.dimensions
    allowed_text = ", ".join(allowed)

    for dimension in group_by:
        if dimension not in allowed:
            hint = " Use time_grain to group by time." if dimension == time_dimension else ""
            raise MetricQueryError(
                f"Cannot group {metric.name} by '{dimension}'. Allowed dimensions: {allowed_text}.{hint}"
            )
    if len(set(group_by)) != len(group_by):
        raise MetricQueryError("group_by lists the same dimension twice.")
    if time_grain is not None and time_grain not in TIME_GRAINS:
        raise MetricQueryError(f"time_grain must be one of: {', '.join(TIME_GRAINS)}.")
    if start_date and end_date and start_date > end_date:
        raise MetricQueryError("start_date is after end_date.")
    if not 1 <= limit <= 10_000:
        raise MetricQueryError("limit must be between 1 and 10000.")

    select: list[str] = []
    order: list[str] = []
    if time_grain:
        select.append(f"CAST(date_trunc('{time_grain}', {quote_ident(time_dimension)}) AS DATE) AS period")
        order.append("period")
    select += [quote_ident(dimension) for dimension in group_by]
    select.append(f"{metric.expression} AS {quote_ident(metric.name)}")
    if not time_grain:
        order.append(f"{quote_ident(metric.name)} DESC NULLS LAST")
    order += [quote_ident(dimension) for dimension in group_by]

    where: list[str] = [f"({metric.filter})"] if metric.filter else []
    params: list[Any] = []
    if start_date:
        where.append(f"{quote_ident(time_dimension)} >= ?")
        params.append(start_date)
    if end_date:
        where.append(f"{quote_ident(time_dimension)} <= ?")
        params.append(end_date)
    for item in filters:
        clause, values = _filter_clause(item, model.name, allowed, time_dimension, known_values)
        where.append(clause)
        params += values

    sql = f"SELECT {', '.join(select)}\nFROM {quote_ident(model.name)}"
    if where:
        sql += "\nWHERE " + "\n  AND ".join(where)
    if time_grain or group_by:
        # One extra row tells the caller that the result was cut off.
        sql += f"\nGROUP BY ALL\nORDER BY {', '.join(order)}\nLIMIT {int(limit) + 1}"
    return CompiledQuery(sql=sql, params=params)


def _filter_clause(
    item: Filter,
    model: str,
    allowed: list[str],
    time_dimension: str | None,
    known_values: Callable[[str, str], list[str] | None] | None,
) -> tuple[str, list[str]]:
    if item.dimension not in allowed:
        hint = " Use start_date and end_date to filter by time." if item.dimension == time_dimension else ""
        raise MetricQueryError(
            f"Cannot filter on '{item.dimension}'. Allowed dimensions: {', '.join(allowed)}.{hint}"
        )
    values = item.value if isinstance(item.value, list) else [item.value]
    if not values:
        raise MetricQueryError(f"The filter on '{item.dimension}' has no values.")
    if item.op in ("=", "!=") and len(values) > 1:
        raise MetricQueryError(f"Use op 'in' or 'not in' to compare '{item.dimension}' with several values.")

    known = known_values(model, item.dimension) if known_values else None
    if known is not None:
        unknown = [value for value in values if value not in known]
        if unknown:
            raise MetricQueryError(
                f"{', '.join(repr(value) for value in unknown)} is not a value of '{item.dimension}'. "
                f"Known values: {', '.join(known)}."
            )

    column = quote_ident(item.dimension)
    operator = _SQL_OPERATORS[item.op]
    if item.op in ("=", "!="):
        return f"{column} {operator} ?", values
    placeholders = ", ".join("?" for _ in values)
    return f"{column} {operator} ({placeholders})", values
