"""Check that the warehouse and the catalog still describe the same thing.

Metadata kept as code only stays useful if something fails when it drifts. This module is what
CI runs: every table and column in the warehouse must be documented, every documented column
must exist with the documented type, personal data must be absent, and every metric expression
must compile. With `data_tests=True` it also runs the data tests declared in the YAML
(not_null, unique, accepted_values, grain uniqueness and references).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

import duckdb

from .build import quote_ident
from .catalog import Catalog, Table, normalise_type


@dataclass(frozen=True)
class Issue:
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.where}: {self.message}"


def validate(catalog: Catalog, con: duckdb.DuckDBPyConnection, data_tests: bool = False) -> list[Issue]:
    issues: list[Issue] = []
    objects = dict(
        con.execute(
            "SELECT table_name, table_type FROM information_schema.tables WHERE table_schema = 'main'"
        ).fetchall()
    )
    db_columns: dict[str, dict[str, str]] = defaultdict(dict)
    columns_sql = (
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'main'"
    )
    for table_name, column_name, data_type in con.execute(columns_sql).fetchall():
        db_columns[table_name][column_name] = normalise_type(data_type)

    for name in sorted(set(objects) - set(catalog.tables)):
        issues.append(Issue(name, "exists in the warehouse but is not documented in the catalog"))

    for table in catalog.tables.values():
        if table.name not in objects:
            issues.append(Issue(table.name, "is documented but missing from the warehouse"))
            continue
        expected_kind = "VIEW" if table.kind == "view" else "BASE TABLE"
        if objects[table.name] != expected_kind:
            issues.append(
                Issue(table.name, f"is a {objects[table.name].lower()} in the warehouse, not a {table.kind}")
            )
        issues += _check_columns(table, db_columns[table.name])

    for metric in catalog.metrics.values():
        where = f" WHERE {metric.filter}" if metric.filter else ""
        try:
            con.execute(f"EXPLAIN SELECT {metric.expression} FROM {quote_ident(metric.model)}{where}")
        except duckdb.Error as exc:
            issues.append(Issue(f"metric {metric.name}", f"does not compile: {_first_line(exc)}"))

    if data_tests and not issues:
        for table in catalog.tables.values():
            issues += _run_data_tests(con, table)
    return issues


def _check_columns(table: Table, actual: dict[str, str]) -> list[Issue]:
    issues = []
    for column in table.published_columns:
        where = f"{table.name}.{column.name}"
        if column.name not in actual:
            issues.append(Issue(where, "is documented but missing from the warehouse"))
        elif actual[column.name] != column.type:
            issues.append(
                Issue(where, f"is {actual[column.name]} in the warehouse but {column.type} in the catalog")
            )
    withheld = {column.name for column in table.withheld_columns}
    for name in actual:
        if name in withheld:
            issues.append(Issue(f"{table.name}.{name}", "is personal data and must not be in the warehouse"))
        elif table.column(name) is None:
            issues.append(Issue(f"{table.name}.{name}", "exists in the warehouse but is not documented"))
    return issues


def _run_data_tests(con: duckdb.DuckDBPyConnection, table: Table) -> list[Issue]:
    checks: list[tuple[str, str]] = []  # (description, SQL returning the number of bad rows)
    source = quote_ident(table.name)
    for column in table.published_columns:
        col = quote_ident(column.name)
        if "not_null" in column.tests:
            checks.append((f"{column.name} has NULLs", f"SELECT COUNT(*) FROM {source} WHERE {col} IS NULL"))
        if "unique" in column.tests:
            checks.append(
                (f"{column.name} has duplicates", f"SELECT COUNT(*) - COUNT(DISTINCT {col}) FROM {source}")
            )
        if column.accepted_values:
            values = ", ".join("'" + value.replace("'", "''") + "'" for value in column.accepted_values)
            checks.append(
                (
                    f"{column.name} has values outside accepted_values",
                    f"SELECT COUNT(*) FROM {source} WHERE {col} IS NOT NULL AND {col} NOT IN ({values})",
                )
            )
        if column.references:
            parent_table, parent_column = column.references.split(".")
            checks.append(
                (
                    f"{column.name} has values missing from {column.references}",
                    f"SELECT COUNT(*) FROM {source} AS child WHERE child.{col} IS NOT NULL AND NOT EXISTS "
                    f"(SELECT 1 FROM {quote_ident(parent_table)} AS parent "
                    f"WHERE parent.{quote_ident(parent_column)} = child.{col})",
                )
            )
    grain = ", ".join(quote_ident(name) for name in table.grain)
    checks.append(
        (
            f"grain ({', '.join(table.grain)}) is not unique",
            f"SELECT COUNT(*) FROM (SELECT {grain} FROM {source} GROUP BY {grain} HAVING COUNT(*) > 1)",
        )
    )

    issues = []
    for description, sql in checks:
        bad_rows = con.execute(sql).fetchone()[0]
        if bad_rows:
            issues.append(Issue(table.name, f"{description} ({bad_rows:,} rows)"))
    return issues


def _first_line(exc: Exception) -> str:
    return str(exc).strip().splitlines()[0]
