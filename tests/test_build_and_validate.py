from pathlib import Path

import duckdb
import pytest

from catalog_mcp.build import build_warehouse
from catalog_mcp.catalog import Catalog, Column, Table
from catalog_mcp.validate import validate
from catalog_mcp.warehouse import Warehouse


def test_personal_data_never_reaches_the_warehouse(warehouse: Warehouse) -> None:
    columns = {
        row[0]
        for row in warehouse.connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'dim_customers'"
        ).fetchall()
    }
    assert columns == {"customer_id", "city", "segment", "signup_date"}


def test_the_warehouse_matches_the_catalog(catalog: Catalog, warehouse: Warehouse) -> None:
    assert validate(catalog, warehouse.connection, data_tests=True) == []


def test_descriptions_are_copied_into_the_database(catalog: Catalog, warehouse: Warehouse) -> None:
    comment = warehouse.connection.execute(
        "SELECT comment FROM duckdb_tables() WHERE table_name = 'fact_orders'"
    ).fetchone()[0]
    assert comment == catalog.tables["fact_orders"].description


def test_the_build_is_reproducible(catalog: Catalog, warehouse: Warehouse, tmp_path: Path) -> None:
    other = tmp_path / "again.duckdb"
    build_warehouse(catalog, other)
    totals = "SELECT COUNT(*), SUM(net_amount), MAX(order_id) FROM order_lines"
    with duckdb.connect(str(other), read_only=True) as con:
        assert con.execute(totals).fetchone() == warehouse.connection.execute(totals).fetchone()


def test_an_undocumented_column_is_reported(catalog: Catalog, warehouse: Warehouse) -> None:
    orders = catalog.tables["fact_orders"]
    trimmed = orders.model_copy(update={"columns": [c for c in orders.columns if c.name != "shipping_fee"]})
    drifted = Catalog(tables={**catalog.tables, "fact_orders": trimmed}, metrics=catalog.metrics)
    messages = [str(issue) for issue in validate(drifted, warehouse.connection)]
    assert messages == ["fact_orders.shipping_fee: exists in the warehouse but is not documented"]


def test_a_metric_that_does_not_compile_is_reported(catalog: Catalog, warehouse: Warehouse) -> None:
    broken = catalog.metrics["gmv"].model_copy(update={"expression": "SUM(gross_amount_eur)"})
    drifted = Catalog(tables=catalog.tables, metrics={**catalog.metrics, "gmv": broken})
    messages = [str(issue) for issue in validate(drifted, warehouse.connection)]
    assert len(messages) == 1
    assert messages[0].startswith("metric gmv: does not compile")


@pytest.fixture
def tiny_catalog() -> Catalog:
    people = Table(
        name="people",
        description="People.",
        grain=["id"],
        owner="test",
        domain="test",
        columns=[
            Column(name="id", type="INTEGER", description="Key.", tests=["unique"]),
            Column(name="email", type="VARCHAR", description="Email.", pii=True),
            Column(name="team", type="VARCHAR", description="Team.", accepted_values=["red", "blue"]),
        ],
    )
    return Catalog(tables={"people": people}, metrics={})


def test_exposed_personal_data_is_reported(tiny_catalog: Catalog) -> None:
    con = duckdb.connect()
    con.execute("CREATE TABLE people AS SELECT 1 AS id, 'a@example.com' AS email, 'red' AS team")
    messages = [str(issue) for issue in validate(tiny_catalog, con)]
    assert messages == ["people.email: is personal data and must not be in the warehouse"]


def test_data_tests_catch_bad_rows(tiny_catalog: Catalog) -> None:
    con = duckdb.connect()
    con.execute("CREATE TABLE people AS SELECT * FROM (VALUES (1, 'red'), (1, 'green')) AS t(id, team)")
    messages = sorted(str(issue) for issue in validate(tiny_catalog, con, data_tests=True))
    assert messages == [
        "people: grain (id) is not unique (1 rows)",
        "people: id has duplicates (1 rows)",
        "people: team has values outside accepted_values (1 rows)",
    ]
