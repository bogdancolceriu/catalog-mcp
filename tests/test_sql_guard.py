import pytest

from catalog_mcp.sql_guard import UnsafeQueryError, check_select, with_row_limit

TABLES = {"fact_orders", "fact_order_items", "dim_customers", "dim_products", "order_lines"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT channel, COUNT(*) FROM fact_orders GROUP BY channel",
        "select * from FACT_ORDERS limit 5",
        "WITH big AS (SELECT * FROM fact_orders WHERE shipping_fee = 0) SELECT COUNT(*) FROM big",
        "SELECT order_id FROM fact_orders UNION ALL SELECT order_id FROM fact_order_items",
        "FROM fact_orders SELECT status, COUNT(*) GROUP BY ALL",
        "SELECT * EXCLUDE (order_ts) FROM fact_orders",
        "SELECT city, ROW_NUMBER() OVER (ORDER BY city) AS n FROM dim_customers QUALIFY n <= 3",
        "SELECT * FROM fact_orders WHERE customer_id IN (SELECT customer_id FROM dim_customers)",
        "SELECT product_name FROM dim_products WHERE product_name GLOB 'Voltix*'",
        "SELECT date_trunc('month', order_date) AS m, SUM(net_amount) FROM main.order_lines GROUP BY 1",
    ],
)
def test_read_only_queries_are_accepted(sql: str) -> None:
    check_select(sql, TABLES)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("DROP TABLE fact_orders", "Only SELECT"),
        ("INSERT INTO fact_orders SELECT * FROM fact_orders", "Only SELECT"),
        ("UPDATE fact_orders SET status = 'delivered'", "Only SELECT"),
        ("DELETE FROM fact_orders", "Only SELECT"),
        ("CREATE TABLE copy AS SELECT * FROM fact_orders", "Only SELECT"),
        ("PRAGMA database_list", "Only SELECT"),
        ("ATTACH 'other.duckdb' AS other", "Only SELECT"),
        ("COPY fact_orders TO 'orders.csv'", "Only SELECT"),
        ("SET threads = 1", "Only SELECT"),
        ("CALL dbgen(sf = 1)", "Only SELECT"),
        ("SELECT 1; DROP TABLE fact_orders", "exactly one"),
        ("SELECT * FROM read_csv('/etc/passwd')", "not allowed"),
        ("SELECT * FROM '/etc/passwd'", "Unknown table"),
        ("SELECT * FROM duckdb_settings()", "duckdb_settings"),
        ("SELECT * FROM range(10)", "Table functions"),
        ("SELECT current_setting('home_directory')", "current_setting"),
        ("SELECT * FROM salaries", "Unknown table 'salaries'"),
        ("SELECT * FROM other_db.main.fact_orders", "plain table names"),
        ("SELECT FROM WHERE", "Could not parse"),
    ],
)
def test_unsafe_queries_are_rejected(sql: str, reason: str) -> None:
    with pytest.raises(UnsafeQueryError, match=reason):
        check_select(sql, TABLES)


def test_the_executed_sql_is_regenerated_from_the_checked_tree() -> None:
    checked = check_select("SELECT 1 AS x FROM fact_orders -- ; DROP TABLE fact_orders", TABLES)
    assert "DROP" not in checked.sql
    assert checked.tables == {"fact_orders"}


def test_ctes_do_not_count_as_unknown_tables() -> None:
    checked = check_select("WITH x AS (SELECT * FROM dim_products) SELECT * FROM x", TABLES)
    assert checked.tables == {"dim_products"}


def test_the_row_limit_wraps_any_existing_limit() -> None:
    checked = check_select("SELECT order_id FROM fact_orders ORDER BY order_id DESC LIMIT 1000000", TABLES)
    assert with_row_limit(checked, 101).endswith("LIMIT 101")


def test_mentioned_columns_are_collected() -> None:
    checked = check_select("SELECT c.email, city FROM dim_customers AS c", TABLES)
    assert checked.columns == {"email", "city"}
