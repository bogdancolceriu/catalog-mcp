"""Build the serving warehouse that the MCP server reads.

The catalog drives the build: it decides the physical type of every column, which columns are
personal data (those are never written) and the SQL of every view. Descriptions are copied into
the database as comments, so any SQL client sees the same documentation as the assistant.
"""

from __future__ import annotations

import csv
import logging
import os
import tempfile
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import duckdb

from .catalog import Catalog, Column, Table
from .datagen import generate

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuildReport:
    db_path: Path
    row_counts: dict[str, int]
    withheld_columns: list[str]


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def quote_literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def build_warehouse(catalog: Catalog, db_path: Path, seed: int = 42) -> BuildReport:
    """Generate the data and write a fresh warehouse file at `db_path`.

    The file is built under a temporary name and moved into place at the end, so a failed
    build never leaves a half-written warehouse behind.
    """
    db_path = Path(db_path)
    data = generate(seed).tables()
    missing = {table.name for table in catalog.base_tables} - set(data)
    if missing:
        raise ValueError(f"The catalog documents tables the generator does not produce: {sorted(missing)}")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    staging = db_path.with_name(db_path.name + ".building")
    _remove(staging)
    row_counts: dict[str, int] = {}

    with tempfile.TemporaryDirectory() as tmp, closing(duckdb.connect(str(staging))) as con:
        for table in catalog.base_tables:
            columns = table.published_columns
            csv_path = Path(tmp) / f"{table.name}.csv"
            _write_csv(csv_path, columns, data[table.name])
            types = ", ".join(f"{quote_literal(c.name)}: {quote_literal(c.type)}" for c in columns)
            con.execute(
                f"CREATE TABLE {quote_ident(table.name)} AS "
                f"SELECT * FROM read_csv(?, header = true, columns = {{{types}}})",
                [str(csv_path)],
            )
            row_counts[table.name] = len(data[table.name])
            log.info("loaded %s: %s rows", table.name, f"{row_counts[table.name]:,}")
        for view in catalog.views:
            con.execute(f"CREATE VIEW {quote_ident(view.name)} AS {view.sql}")
        for table in catalog.tables.values():
            _write_comments(con, table)
        con.execute("CHECKPOINT")

    # A leftover write-ahead log next to the old file would be replayed onto the new one.
    _remove(Path(str(db_path) + ".wal"))
    try:
        os.replace(staging, db_path)
    except PermissionError as exc:  # Windows keeps open files locked
        raise RuntimeError(f"{db_path} is in use. Stop the MCP server and build again.") from exc

    withheld = [f"{t.name}.{c.name}" for t in catalog.tables.values() for c in t.withheld_columns]
    return BuildReport(db_path=db_path, row_counts=row_counts, withheld_columns=withheld)


def _write_csv(path: Path, columns: list[Column], rows: list[dict]) -> None:
    # Only the published columns are written: personal data never touches the disk.
    names = [column.name for column in columns]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(names)
        for row in rows:
            writer.writerow([_csv_value(row[name]) for name in names])


def _csv_value(value: object) -> object:
    if isinstance(value, datetime | date):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    return value


def _write_comments(con: duckdb.DuckDBPyConnection, table: Table) -> None:
    kind = "VIEW" if table.kind == "view" else "TABLE"
    con.execute(f"COMMENT ON {kind} {quote_ident(table.name)} IS {quote_literal(table.description)}")
    for column in table.published_columns:
        target = f"{quote_ident(table.name)}.{quote_ident(column.name)}"
        con.execute(f"COMMENT ON COLUMN {target} IS {quote_literal(column.description)}")


def _remove(path: Path) -> None:
    if path.exists():
        path.unlink()
