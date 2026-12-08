"""Static checks on SQL written by the assistant, before it reaches the database.

The guard parses the query with sqlglot and accepts it only if it is exactly one SELECT that
reads catalog tables. It rejects writes and DDL, PRAGMA, ATTACH, COPY, several statements in one
string, table functions such as read_csv() or duckdb_settings(), and functions that expose the
server's configuration. The query that runs is the one re-generated from the checked syntax
tree, without comments, not the original string, so the database never executes text the guard
did not see.

This is the first line of defence. The read-only sandbox in warehouse.py is the second one.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

# sqlglot logs a warning for syntax it does not know before falling back; we reject such SQL anyway.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

_FORBIDDEN_NODE_NAMES = (
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "TruncateTable", "Command",
    "Copy", "Attach", "Detach", "Pragma", "Set", "Use", "Transaction", "Commit", "Rollback",
    "Describe", "Summarize", "Install", "Load", "Export",
)  # fmt: skip
_FORBIDDEN_NODES = tuple(getattr(exp, name) for name in _FORBIDDEN_NODE_NAMES if hasattr(exp, name))
# Table functions are already blocked by the table check below; these are scalar functions that
# would reveal the server's configuration, plus belt-and-braces names for file and query access.
_FORBIDDEN_FUNCTION_PREFIXES = (
    "current_setting", "getenv", "duckdb_", "pragma_", "read_", "sniff_csv", "parquet_", "query",
)  # fmt: skip


class UnsafeQueryError(ValueError):
    """The SQL was rejected; the message tells the model how to fix it."""


@dataclass(frozen=True)
class CheckedQuery:
    sql: str  # the query re-generated from the checked syntax tree
    tables: frozenset[str]  # catalog tables it reads
    columns: frozenset[str]  # column names it mentions, lower-cased
    tree: exp.Query


def check_select(sql: str, allowed_tables: set[str]) -> CheckedQuery:
    """Accept exactly one read-only SELECT over `allowed_tables`, or raise UnsafeQueryError."""
    try:
        statements = [statement for statement in sqlglot.parse(sql, read="duckdb") if statement is not None]
    except SqlglotError as exc:
        reason = str(exc).strip().splitlines()[0] if str(exc).strip() else "syntax error"
        raise UnsafeQueryError(
            f"Could not parse the SQL ({reason}). Write one standard SELECT query."
        ) from exc
    if len(statements) != 1:
        raise UnsafeQueryError("Send exactly one SELECT statement, without semicolon-separated extras.")
    tree = statements[0]
    if not isinstance(tree, exp.Query):
        raise UnsafeQueryError(f"Only SELECT queries are allowed, got {type(tree).__name__.upper()}.")

    for node in tree.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise UnsafeQueryError(f"{type(node).__name__.upper()} is not allowed: this server is read-only.")
        if isinstance(node, exp.Func):
            name = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
            if name.startswith(_FORBIDDEN_FUNCTION_PREFIXES):
                raise UnsafeQueryError(f"The function {name}() is not allowed here.")

    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    used: set[str] = set()
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise UnsafeQueryError("Table functions are not allowed. Read from the catalog tables instead.")
        if table.catalog or (table.db and table.db.lower() != "main"):
            raise UnsafeQueryError(f"Use plain table names, not '{table.sql(dialect='duckdb')}'.")
        name = table.name.lower()
        if name in cte_names:
            continue
        if name not in allowed_tables:
            known = ", ".join(sorted(allowed_tables))
            raise UnsafeQueryError(f"Unknown table '{table.name}'. Available tables: {known}.")
        used.add(name)
    columns = frozenset(column.name.lower() for column in tree.find_all(exp.Column))
    return CheckedQuery(
        sql=tree.sql(dialect="duckdb", comments=False), tables=frozenset(used), columns=columns, tree=tree
    )


def with_row_limit(query: CheckedQuery, limit: int) -> str:
    """Wrap the checked query so the database stops after `limit` rows, whatever LIMIT it had."""
    wrapped = exp.select("*").from_(query.tree.subquery("q", copy=True)).limit(limit)
    return wrapped.sql(dialect="duckdb", comments=False)
