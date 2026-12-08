"""Metric compilation, plus the patterns planted in the synthetic data (see datagen.py)."""

import statistics
from datetime import date

import pytest

from catalog_mcp.catalog import Catalog
from catalog_mcp.datagen import black_friday
from catalog_mcp.metrics import Filter, MetricQueryError, compile_metric_query
from catalog_mcp.warehouse import Warehouse


def run(warehouse: Warehouse, catalog: Catalog, metric: str, **kwargs) -> list[dict]:
    compiled = compile_metric_query(catalog, metric, known_values=warehouse.distinct_values, **kwargs)
    return warehouse.query(compiled.sql, compiled.params, max_rows=10_000).rows


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"metric_name": "profit"}, "Unknown metric 'profit'"),
        ({"metric_name": "gmv", "group_by": ["order_date"]}, "Use time_grain"),
        ({"metric_name": "gmv", "group_by": ["status"]}, "Cannot group gmv by 'status'"),
        ({"metric_name": "gmv", "group_by": ["city", "city"]}, "same dimension twice"),
        ({"metric_name": "gmv", "time_grain": "fortnight"}, "time_grain must be one of"),
        (
            {"metric_name": "gmv", "start_date": date(2026, 2, 1), "end_date": date(2026, 1, 1)},
            "after end_date",
        ),
        (
            {"metric_name": "gmv", "filters": [Filter(dimension="order_date", value="2026-01-01")]},
            "start_date",
        ),
        (
            {"metric_name": "gmv", "filters": [Filter(dimension="city", value=["Arad", "Sibiu"])]},
            "Use op 'in'",
        ),
    ],
)
def test_requests_that_do_not_fit_the_metric_are_explained(
    catalog: Catalog, kwargs: dict, message: str
) -> None:
    metric_name = kwargs.pop("metric_name")
    with pytest.raises(MetricQueryError, match=message):
        compile_metric_query(catalog, metric_name, **kwargs)


def test_unknown_filter_values_list_the_known_ones(catalog: Catalog, warehouse: Warehouse) -> None:
    with pytest.raises(MetricQueryError, match=r"'Cluj' is not a value of 'city'.*Cluj-Napoca"):
        compile_metric_query(
            catalog,
            "gmv",
            filters=[Filter(dimension="city", value="Cluj")],
            known_values=warehouse.distinct_values,
        )


def test_filter_values_are_bound_not_inlined(catalog: Catalog) -> None:
    sneaky = "x' OR 1=1 --"
    compiled = compile_metric_query(catalog, "orders", filters=[Filter(dimension="brand", value=sneaky)])
    assert sneaky not in compiled.sql
    assert compiled.params == [sneaky]


def test_net_revenue_matches_a_hand_written_query(catalog: Catalog, warehouse: Warehouse) -> None:
    expected = warehouse.query(
        "SELECT SUM(net_amount) AS total FROM order_lines WHERE status = 'delivered'", max_rows=1
    ).rows[0]["total"]
    assert run(warehouse, catalog, "net_revenue") == [{"net_revenue": expected}]


def test_a_breakdown_adds_up_to_the_total(catalog: Catalog, warehouse: Warehouse) -> None:
    total = run(warehouse, catalog, "gmv")[0]["gmv"]
    by_category = run(warehouse, catalog, "gmv", group_by=["category"])
    assert len(by_category) == 10
    assert sum(row["gmv"] for row in by_category) == pytest.approx(total)


def test_monthly_series_covers_the_whole_period(catalog: Catalog, warehouse: Warehouse) -> None:
    rows = run(warehouse, catalog, "orders", time_grain="month", limit=100)
    assert [rows[0]["period"], rows[-1]["period"]] == ["2025-01-01", "2026-11-01"]
    assert len(rows) == 23


def test_dates_are_inclusive(catalog: Catalog, warehouse: Warehouse) -> None:
    day = date(2026, 3, 10)
    rows = run(warehouse, catalog, "orders", time_grain="day", start_date=day, end_date=day)
    assert [row["period"] for row in rows] == ["2026-03-10"]


def test_black_friday_is_the_busiest_day(catalog: Catalog, warehouse: Warehouse) -> None:
    rows = run(warehouse, catalog, "orders", time_grain="day", limit=1000)
    by_day = {row["period"]: row["orders"] for row in rows}
    median = statistics.median(by_day.values())
    for year in (2025, 2026):
        assert by_day[black_friday(year).isoformat()] > 4 * median


def test_fashion_has_the_highest_return_rate(catalog: Catalog, warehouse: Warehouse) -> None:
    rows = run(warehouse, catalog, "return_rate", group_by=["category"])
    assert rows[0]["category"] == "Fashion"
    assert rows[0]["return_rate"] > 2 * rows[-1]["return_rate"]


def test_the_app_gains_share(catalog: Catalog, warehouse: Warehouse) -> None:
    rows = run(warehouse, catalog, "orders", group_by=["channel"], time_grain="year")
    share = {}
    for year in ("2025-01-01", "2026-01-01"):
        counts = {row["channel"]: row["orders"] for row in rows if row["period"] == year}
        share[year] = counts["app"] / (counts["app"] + counts["web"])
    assert share["2026-01-01"] > share["2025-01-01"] + 0.05


def test_cash_on_delivery_is_cancelled_more_often(catalog: Catalog, warehouse: Warehouse) -> None:
    rows = run(warehouse, catalog, "cancellation_rate", group_by=["payment_method"])
    rates = {row["payment_method"]: row["cancellation_rate"] for row in rows}
    assert rates["cash_on_delivery"] > 2 * rates["card"]
