"""Read-only, sandboxed access to the serving warehouse.

DuckDB itself enforces the sandbox. The file is opened read-only, access to the file system and
the network is switched off (no read_csv('/etc/passwd'), COPY, ATTACH or INSTALL), memory is
capped and the configuration is locked so a query cannot switch any of it back on. The SQL
guard runs before this, but the sandbox does not rely on the guard being bug-free.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from datetime import time as clock_time
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from .build import quote_ident


class QueryTimeoutError(Exception):
    """The query ran longer than the configured limit and was interrupted."""


@dataclass(frozen=True)
class QueryOutcome:
    columns: list[str]
    rows: list[dict[str, Any]]
    truncated: bool
    elapsed_ms: int


class Warehouse:
    def __init__(
        self, db_path: Path, *, timeout_s: float = 10.0, memory_limit: str = "1GB", threads: int = 4
    ) -> None:
        self.db_path = Path(db_path)
        if not self.db_path.exists():
            raise FileNotFoundError(f"No warehouse at {self.db_path}. Run `catalog-mcp build` first.")
        self.timeout_s = timeout_s
        self._con = duckdb.connect(
            str(self.db_path),
            read_only=True,
            config={
                "enable_external_access": False,
                "autoload_known_extensions": False,
                "autoinstall_known_extensions": False,
                "memory_limit": memory_limit,
                "threads": threads,
                "lock_configuration": True,
            },
        )
        self._row_counts: dict[str, int] = {}
        self._distinct_values: dict[tuple[str, str], list[str] | None] = {}

    @property
    def connection(self) -> duckdb.DuckDBPyConnection:
        """The sandboxed connection, for trusted internal checks such as validation."""
        return self._con

    def close(self) -> None:
        self._con.close()

    def query(
        self, sql: str, params: list[Any] | None = None, *, max_rows: int, timeout_s: float | None = None
    ) -> QueryOutcome:
        """Run one query and return at most `max_rows` rows.

        Each call gets its own cursor, so concurrent requests do not share state, and a timer
        interrupts the query if it runs too long.
        """
        limit = timeout_s or self.timeout_s
        cursor = self._con.cursor()
        timer = threading.Timer(limit, cursor.interrupt)
        started = time.perf_counter()
        timer.start()
        try:
            cursor.execute(sql, params or [])
            columns = [description[0] for description in cursor.description]
            raw_rows = cursor.fetchmany(max_rows + 1)
        except duckdb.InterruptException as exc:
            raise QueryTimeoutError(
                f"The query was stopped after {limit:g} seconds. Narrow it down with filters or aggregation."
            ) from exc
        finally:
            timer.cancel()
            cursor.close()
        rows = [dict(zip(columns, map(to_json_value, row), strict=True)) for row in raw_rows[:max_rows]]
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        return QueryOutcome(columns, rows, truncated=len(raw_rows) > max_rows, elapsed_ms=elapsed_ms)

    def _fetchall(self, sql: str) -> list[tuple]:
        # Tools run in worker threads, and a DuckDB connection must not be shared between threads,
        # so even these small internal queries get their own cursor.
        with self._con.cursor() as cursor:
            return cursor.execute(sql).fetchall()

    def row_count(self, table: str) -> int:
        """Row count of a catalog table. Only call it with names taken from the catalog."""
        if table not in self._row_counts:
            self._row_counts[table] = self._fetchall(f"SELECT COUNT(*) FROM {quote_ident(table)}")[0][0]
        return self._row_counts[table]

    def sample_rows(
        self, table: str, columns: list[str], order_by: list[str], n: int = 3
    ) -> list[dict[str, Any]]:
        select = ", ".join(quote_ident(column) for column in columns)
        order = ", ".join(quote_ident(column) for column in order_by)
        sql = f"SELECT {select} FROM {quote_ident(table)} ORDER BY {order} LIMIT {int(n)}"
        return self.query(sql, max_rows=n).rows

    def distinct_values(self, table: str, column: str, max_values: int = 50) -> list[str] | None:
        """Distinct values of a low-cardinality column, or None if it has more than `max_values`."""
        key = (table, column)
        if key not in self._distinct_values:
            sql = (
                f"SELECT DISTINCT CAST({quote_ident(column)} AS VARCHAR) AS value FROM {quote_ident(table)} "
                f"WHERE {quote_ident(column)} IS NOT NULL ORDER BY value LIMIT {int(max_values) + 1}"
            )
            values = [row[0] for row in self._fetchall(sql)]
            self._distinct_values[key] = values if len(values) <= max_values else None
        return self._distinct_values[key]


def to_json_value(value: Any) -> Any:
    """Convert DuckDB results to values that serialise cleanly to JSON for the model."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime | date | clock_time):
        return value.isoformat()
    if isinstance(value, bytes | bytearray | memoryview):
        return f"<{len(value)} bytes>"
    if isinstance(value, list | tuple):
        return [to_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): to_json_value(item) for key, item in value.items()}
    if isinstance(value, int | float | str | bool) or value is None:
        return value
    return str(value)
