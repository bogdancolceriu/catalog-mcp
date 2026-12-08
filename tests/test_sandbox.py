"""The database sandbox must hold even if the SQL guard is bypassed, so these tests skip it."""

import time
from pathlib import Path

import duckdb
import pytest

from catalog_mcp.warehouse import QueryTimeoutError, Warehouse


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_text('/etc/hostname')",
        "COPY fact_orders TO 'orders.csv'",
        "CREATE TABLE stolen AS SELECT * FROM fact_orders",
        "DELETE FROM fact_orders",
        "ATTACH ':memory:' AS scratch",
        "INSTALL httpfs",
        "SET enable_external_access = true",
        "SET memory_limit = '64GB'",
    ],
)
def test_the_database_refuses_files_writes_and_settings(warehouse: Warehouse, sql: str) -> None:
    with pytest.raises(duckdb.Error):
        warehouse.query(sql, max_rows=10)


def test_long_queries_are_interrupted(db_path: Path) -> None:
    impatient = Warehouse(db_path, timeout_s=0.5)
    started = time.perf_counter()
    with pytest.raises(QueryTimeoutError, match=r"stopped after 0\.5 seconds"):
        impatient.query("SELECT COUNT(*) FROM order_lines a, order_lines b", max_rows=1)
    assert time.perf_counter() - started < 5
    assert impatient.query("SELECT 1 AS ok", max_rows=1).rows == [{"ok": 1}]


def test_results_are_capped(warehouse: Warehouse) -> None:
    outcome = warehouse.query("SELECT order_id FROM fact_orders", max_rows=5)
    assert len(outcome.rows) == 5
    assert outcome.truncated


def test_values_are_json_friendly(warehouse: Warehouse) -> None:
    row = warehouse.query(
        "SELECT order_date, order_ts, shipping_fee FROM fact_orders LIMIT 1", max_rows=1
    ).rows[0]
    assert isinstance(row["order_date"], str)
    assert isinstance(row["order_ts"], str)
    assert isinstance(row["shipping_fee"], float)
