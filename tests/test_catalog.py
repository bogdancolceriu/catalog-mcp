import shutil
from pathlib import Path

import pytest

from catalog_mcp.catalog import Catalog, CatalogError, table_markdown


def test_loads_every_table_and_metric(catalog: Catalog) -> None:
    assert set(catalog.tables) == {
        "dim_customers",
        "dim_products",
        "fact_orders",
        "fact_order_items",
        "order_lines",
    }
    assert {"gmv", "net_revenue", "orders", "average_order_value", "return_rate"} <= set(catalog.metrics)


def test_personal_data_is_marked_in_the_catalog(catalog: Catalog) -> None:
    customers = catalog.tables["dim_customers"]
    assert {column.name for column in customers.withheld_columns} == {"full_name", "email", "phone"}
    assert "email" not in {column.name for column in customers.published_columns}


@pytest.fixture
def catalog_copy(catalog_dir: Path, tmp_path: Path) -> Path:
    copy = tmp_path / "catalog"
    shutil.copytree(catalog_dir, copy)
    return copy


def test_a_typo_in_a_yaml_key_fails_loudly(catalog_copy: Path) -> None:
    path = catalog_copy / "tables" / "fact_orders.yml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("description:", "descripton:", 1), encoding="utf-8"
    )
    with pytest.raises(CatalogError, match="descripton"):
        Catalog.load(catalog_copy)


def test_a_metric_on_an_unknown_model_is_rejected(catalog_copy: Path) -> None:
    path = catalog_copy / "metrics.yml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("model: order_lines", "model: orders_v2", 1), "utf-8"
    )
    with pytest.raises(CatalogError, match="unknown model 'orders_v2'"):
        Catalog.load(catalog_copy)


def test_a_reference_to_personal_data_is_rejected(catalog_copy: Path) -> None:
    path = catalog_copy / "tables" / "fact_orders.yml"
    text = path.read_text(encoding="utf-8").replace("dim_customers.customer_id", "dim_customers.email")
    path.write_text(text, encoding="utf-8")
    with pytest.raises(CatalogError, match="not a published column"):
        Catalog.load(catalog_copy)


@pytest.mark.parametrize(
    ("query", "expected_first"),
    [
        ("revenue by city", "net_revenue"),
        ("sales", "net_revenue"),
        ("retururi", "return_rate"),
        ("basket size", "average_order_value"),
    ],
)
def test_search_puts_the_governed_metric_first(catalog: Catalog, query: str, expected_first: str) -> None:
    hits = catalog.search(query)
    assert hits[0].kind == "metric"
    assert hits[0].name == expected_first


def test_search_ignores_empty_queries(catalog: Catalog) -> None:
    assert catalog.search("the of and") == []


def test_markdown_explains_withheld_columns(catalog: Catalog) -> None:
    text = table_markdown(catalog.tables["dim_customers"], row_count=10)
    assert "Withheld as personal data" in text
    assert "| email |" not in text
